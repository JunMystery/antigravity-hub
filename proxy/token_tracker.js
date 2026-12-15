const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const { getDb } = require("./db");

function getConfigDir() {
  if (process.platform === "win32" && process.env.APPDATA) {
    return path.join(process.env.APPDATA, "antigravity-launcher");
  }
  return path.join(os.homedir(), ".config", "antigravity-launcher");
}

function getTokenMetricsPath(customConfigDir = null) {
  const dir = customConfigDir || getConfigDir();
  return path.join(dir, "token_metrics.json");
}

function extractUsageMetadata(text) {
  if (!text || typeof text !== "string") return null;
  if (!text.includes("usageMetadata") && !text.includes("promptTokenCount") && !text.includes("prompt_token_count") && !text.includes("input_tokens")) return null;

  const sentMatch = text.match(/"prompt(?:TokenCount|_token_count)"\s*:\s*(\d+)/) ||
                    text.match(/"input_tokens"\s*:\s*(\d+)/);
  const recvMatch = text.match(/"candidates(?:TokenCount|_token_count)"\s*:\s*(\d+)/) ||
                    text.match(/"output_tokens"\s*:\s*(\d+)/);
  const cachedMatch = text.match(/"cached(?:ContentTokenCount|_content_token_count)"\s*:\s*(\d+)/) ||
                      text.match(/"cache_read_input_tokens"\s*:\s*(\d+)/);
  const totalMatch = text.match(/"total(?:TokenCount|_token_count)"\s*:\s*(\d+)/);

  if (!sentMatch && !recvMatch && !totalMatch) return null;

  const sent = sentMatch ? parseInt(sentMatch[1], 10) : 0;
  const received = recvMatch ? parseInt(recvMatch[1], 10) : 0;
  const cached = cachedMatch ? parseInt(cachedMatch[1], 10) : 0;
  const total = totalMatch ? parseInt(totalMatch[1], 10) : (sent + received);

  return { sent, received, cached, total };
}

function _resolveDbTarget(target) {
  if (target && typeof target === "object" && target.DB_FILE) {
    return getDb(target.DB_FILE, target.CONFIG_DIR || path.dirname(target.DB_FILE), {
      accounts: target.ACCOUNTS_FILE,
      profiles: target.PROFILES_FILE,
      rotator_state: target.ROTATOR_STATE_FILE
    });
  }
  if (typeof target === "string" && !target.endsWith(".json")) {
    const dbPath = path.join(target, "antigravity.db");
    return getDb(dbPath, target);
  }
  return null;
}

function loadTokenMetrics(targetOrPath) {
  const dbInst = _resolveDbTarget(targetOrPath);
  if (dbInst) {
    try {
      return dbInst.loadTokenMetrics();
    } catch (_) {}
  }
  const filePath = typeof targetOrPath === "string"
    ? (targetOrPath.endsWith(".json") ? targetOrPath : getTokenMetricsPath(targetOrPath))
    : getTokenMetricsPath(targetOrPath?.CONFIG_DIR);
  try {
    if (fs.existsSync(filePath)) {
      const raw = fs.readFileSync(filePath, "utf8");
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object") {
        if (!parsed.lifetime) parsed.lifetime = { sent: 0, received: 0, cached: 0, total: 0, requests: 0 };
        if (!parsed.hourly) parsed.hourly = {};
        return parsed;
      }
    }
  } catch (_) {}
  return {
    lifetime: { sent: 0, received: 0, cached: 0, total: 0, requests: 0 },
    hourly: {}
  };
}

function recordTokens(metrics, targetOrDir = null) {
  if (!metrics || typeof metrics !== "object") return;
  const dbInst = _resolveDbTarget(targetOrDir);
  if (dbInst) {
    try {
      dbInst.recordTokens(metrics);
      return;
    } catch (err) {
      console.error(`[TOKEN-TRACKER-ERR] Failed to record tokens in SQLite: ${err.message}`);
      return;
    }
  }
  const customDir = typeof targetOrDir === "object" ? targetOrDir?.CONFIG_DIR : targetOrDir;
  const dir = customDir || getConfigDir();
  const dbPath = path.join(dir, "antigravity.db");
  try {
    getDb(dbPath, dir).recordTokens(metrics);
  } catch (err) {
    console.error(`[TOKEN-TRACKER-ERR] Failed to record tokens: ${err.message}`);
  }
}

function formatTokenCount(count) {
  if (!count || count <= 0) return "0";
  // Định dạng số nguyên có dấu phẩy phân cách nghìn, triệu, tỉ (000,000)
  return Math.round(count).toLocaleString("en-US");
}

module.exports = {
  getConfigDir,
  getTokenMetricsPath,
  extractUsageMetadata,
  loadTokenMetrics,
  recordTokens,
  formatTokenCount
};
