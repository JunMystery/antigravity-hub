const fs = require("node:fs");
const path = require("node:path");
const { getDb } = require("./db");

const refreshPromises = new Map();

/**
 * Chuyển đổi an toàn giá trị expiresAt thành Epoch timestamp (ms).
 * Khắc phục triệt để lỗi ISO String (e.g. "2026-11-13T...") trừ số ra NaN.
 */
function getExpiresAtEpoch(val) {
  if (!val) return 0;
  if (typeof val === "number") return val;
  const parsed = Date.parse(val);
  return Number.isNaN(parsed) ? 0 : parsed;
}

/**
 * Ghi đè Access Token và expiresAt mới vào file accounts.json
 */
function persistAccountToken(account, targetOrConfig) {
  if (!account || !account.accessToken || !targetOrConfig) return;
  const dbPath = typeof targetOrConfig === "object" ? targetOrConfig.DB_FILE : null;
  if (dbPath) {
    try {
      const db = getDb(dbPath, targetOrConfig.CONFIG_DIR || path.dirname(dbPath));
      if (db.updateAccountToken(account)) {
        db.insertLog({
          kind: "auth",
          tag: "GENERAL",
          action: "Save Token",
          accountEmail: account.email || "",
          details: `Saved updated token for ${account.email || ""}`
        });
      }
    } catch (err) {
      console.error(`[AUTH-PERSIST-ERR] SQLite token update failed: ${err.message}`);
    }
    return;
  }
  const accountsFile = typeof targetOrConfig === "string" ? targetOrConfig : targetOrConfig.ACCOUNTS_FILE;
  if (!account || !account.accessToken || !accountsFile || !fs.existsSync(accountsFile)) {
    return;
  }
  try {
    const raw = JSON.parse(fs.readFileSync(accountsFile, "utf8"));
    let found = false;
    for (const a of raw.accounts || []) {
      const matchId = a.id && a.id === account.id;
      const matchEmail = a.email && a.email.toLowerCase() === (account.email || "").toLowerCase();
      if (matchId || matchEmail) {
        a.accessToken = account.accessToken;
        if (account.refreshToken) {
          a.refreshToken = account.refreshToken;
        }
        a.expiresAt = new Date(account.expiresAt).toISOString();
        found = true;
        break;
      }
    }
    if (found) {
      fs.writeFileSync(accountsFile, JSON.stringify(raw, null, 2), { encoding: "utf8", mode: 0o600 });
      console.log(`[AUTH-PERSIST] [SAVE] Đã lưu Access Token mới cho [${account.email}] vào accounts.json`);
    }
  } catch (err) {
    console.error(`[AUTH-PERSIST-ERR] Lỗi ghi accounts.json: ${err.message}`);
  }
}

/**
 * Tự động cấp mới Google OAuth Access Token bằng Refresh Token (Deduplicated)
 */
async function refreshGoogleAccessToken(account, config) {
  if (!account || !account.refreshToken) return null;

  const refreshKey = account.id || account.email || "default";
  if (refreshPromises.has(refreshKey)) {
    return refreshPromises.get(refreshKey);
  }

  const refreshPromise = (async () => {
    try {
      const plainRefreshToken = account.refreshToken;
      const signal = typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function"
        ? AbortSignal.timeout(15000)
        : undefined;
      const res = await fetch("https://oauth2.googleapis.com/token", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        signal,
        body: new URLSearchParams({
          client_id: config.GOOGLE_CLIENT_ID,
          client_secret: config.GOOGLE_CLIENT_SECRET,
          grant_type: "refresh_token",
          refresh_token: plainRefreshToken
        })
      });

      if (!res.ok) {
        const errText = await res.text();
        console.error(`[AUTH-ERR] Refresh token thất bại cho ${account.email}: HTTP ${res.status} - ${errText}`);
        if (errText.includes("invalid_grant")) {
          account.unhealthyUntil = Date.now() + 5 * 60 * 1000;
          console.warn(`[AUTH-ERR] Tai khoan ${account.email} bi invalid_grant. Tam danh dau unhealthy trong 5 phut.`);
        }
        return null;
      }

      const data = await res.json();
      account.accessToken = data.access_token;
      account.refreshToken = plainRefreshToken;
      account.expiresAt = Date.now() + (data.expires_in || 3600) * 1000;
      account.unhealthyUntil = 0;
      console.log(`[AUTH-REFRESH] [OK] Đã tự động cấp mới Token từ Google cho: ${account.email}`);

      if (config?.DB_FILE) {
        try {
          const db = getDb(config.DB_FILE, config.CONFIG_DIR || path.dirname(config.DB_FILE));
          db.insertLog({
            kind: "auth",
            tag: "GENERAL",
            action: "Refresh Token",
            accountEmail: account.email || "",
            details: `Refreshed OAuth access token for ${account.email || ""}`
          });
        } catch (_) {}
      }

      persistAccountToken(account, config?.DB_FILE ? config : config?.ACCOUNTS_FILE);
      return account;
    } catch (err) {
      console.error(`[AUTH-ERR] Lỗi gọi Google OAuth token: ${err.message}`);
      return null;
    }
  })();

  refreshPromises.set(refreshKey, refreshPromise);
  refreshPromise.finally(() => {
    refreshPromises.delete(refreshKey);
  });
  return refreshPromise;
}

/**
 * Kiểm tra và chủ động refresh tất cả token sắp hết hạn (< 15 phút)
 */
async function checkProactiveTokenRefresh(allAccounts, config) {
  const now = Date.now();
  for (const acc of allAccounts) {
    const expiresMs = getExpiresAtEpoch(acc.expiresAt);
    if ((!acc.unhealthyUntil || acc.unhealthyUntil <= now) && (!acc.accessToken || expiresMs - now < 15 * 60 * 1000)) {
      await refreshGoogleAccessToken(acc, config);
    }
  }
}

/**
 * Đảm bảo tài khoản có token hợp lệ trước khi gửi request (< 5 phút tự refresh)
 */
async function ensureValidToken(account, config) {
  if (!account) return null;
  const expiresMs = getExpiresAtEpoch(account.expiresAt);
  if (!account.accessToken || expiresMs - Date.now() < 5 * 60 * 1000) {
    await refreshGoogleAccessToken(account, config);
  }
  return account.accessToken;
}

module.exports = {
  getExpiresAtEpoch,
  persistAccountToken,
  refreshGoogleAccessToken,
  checkProactiveTokenRefresh,
  ensureValidToken
};
