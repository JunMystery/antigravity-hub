/**
 * Shared WAL-mode SQLite storage layer for Antigravity Micro-Proxy.
 * Uses Node.js built-in node:sqlite (DatabaseSync) with zero external dependencies.
 */

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { DatabaseSync } = require("node:sqlite");

const SCHEMA_VERSION = "1";
const MAX_LOG_ROWS = 10000;
const ACCOUNT_COLS = new Set([
  "id", "email", "name", "accessToken", "refreshToken", "expiresAt", "projectId"
]);
const PROFILE_COLS = new Set([
  "id", "email", "name", "order", "enabled", "data_dir", "created_at",
  "quota_5h_val", "quota_5h", "quota_5h_valid", "quota_5h_reset",
  "quota_weekly_val", "quota_weekly", "quota_weekly_valid", "quota_weekly_reset",
  "quota_timestamp"
]);

const _instances = new Map();

function loadJsonWithFallback(primaryPath) {
  if (!primaryPath) return null;
  for (const candidate of [primaryPath, `${primaryPath}.bak`]) {
    if (fs.existsSync(candidate)) {
      try {
        const parsed = JSON.parse(fs.readFileSync(candidate, "utf8"));
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          return parsed;
        }
      } catch (_) {}
    }
  }
  return null;
}

function archiveLegacyFiles(configDir, legacyPaths) {
  const candidates = [];
  for (const key of ["accounts", "profiles", "token_metrics", "rotator_state"]) {
    const p = legacyPaths[key];
    if (p) candidates.push(p, `${p}.bak`, `${p}.tmp`);
  }
  const backupDir = path.join(configDir, "legacy_json_backup");
  let movedAny = false;
  for (const src of candidates) {
    if (src && fs.existsSync(src)) {
      try {
        if (!movedAny) {
          fs.mkdirSync(backupDir, { recursive: true });
          movedAny = true;
        }
        let dst = path.join(backupDir, path.basename(src));
        if (fs.existsSync(dst)) dst = `${dst}.${Math.floor(Date.now() / 1000)}`;
        try {
          fs.renameSync(src, dst);
        } catch (_) {
          fs.copyFileSync(src, dst);
          fs.unlinkSync(src);
        }
      } catch (_) {}
    }
  }
  const proxyLog = path.join(configDir, "proxy.log");
  if (fs.existsSync(proxyLog)) {
    try { fs.unlinkSync(proxyLog); } catch (_) {}
  }
}

function applySchema(db, isFreshDb) {
  db.exec("PRAGMA busy_timeout = 5000;");
  if (isFreshDb) {
    db.exec("PRAGMA auto_vacuum = INCREMENTAL;");
  }
  db.exec(`
    PRAGMA journal_mode = WAL;
    PRAGMA synchronous = NORMAL;
    PRAGMA cache_size = -2000;
    PRAGMA temp_store = FILE;
    PRAGMA mmap_size = 0;
    PRAGMA foreign_keys = ON;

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
  `);
}

function getMetaStmt(db, key, fallback = "0") {
  const row = db.prepare("SELECT value FROM meta WHERE key = ?").get(key);
  return row ? String(row.value) : fallback;
}

function setMetaStmt(db, key, value) {
  db.prepare(
    "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value"
  ).run(key, String(value));
}

function bumpRevStmt(db, key) {
  const cur = parseInt(getMetaStmt(db, key, "0"), 10);
  const nxt = Number.isFinite(cur) ? cur + 1 : 1;
  setMetaStmt(db, key, String(nxt));
  return nxt;
}

function buildExtraJson(obj, skipCols) {
  const extra = {};
  for (const [k, v] of Object.entries(obj)) {
    if (!skipCols.has(k)) extra[k] = v;
  }
  return JSON.stringify(extra);
}

function mapAccountRow(row) {
  let extra = {};
  if (row.extra_json) {
    try {
      const parsed = JSON.parse(row.extra_json);
      if (parsed && typeof parsed === "object") extra = parsed;
    } catch (_) {}
  }
  return {
    ...extra,
    id: row.id,
    email: row.email,
    name: row.name || row.email,
    accessToken: row.access_token,
    refreshToken: row.refresh_token,
    expiresAt: row.expires_at,
    projectId: row.project_id || "aicode-consumers"
  };
}

function migrateAccountsTable(db, accData, nowMs) {
  if (!accData || !Array.isArray(accData.accounts)) return;
  if (db.prepare("SELECT COUNT(*) AS cnt FROM accounts").get().cnt !== 0) return;
  const insAcc = db.prepare(`
    INSERT INTO accounts
      (id, email, name, access_token, refresh_token, expires_at, project_id, extra_json, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(email) DO UPDATE SET
      name = excluded.name,
      access_token = excluded.access_token,
      refresh_token = excluded.refresh_token,
      expires_at = excluded.expires_at,
      project_id = excluded.project_id,
      extra_json = excluded.extra_json,
      updated_at = excluded.updated_at
  `);
  for (const acc of accData.accounts) {
    if (!acc || typeof acc !== "object") continue;
    const email = String(acc.email || acc.name || "").trim();
    const accId = String(acc.id || email || `acc_${nowMs}`).trim();
    if (!email && !accId) continue;
    insAcc.run(
      accId,
      email || accId,
      String(acc.name || email || ""),
      String(acc.accessToken || ""),
      String(acc.refreshToken || ""),
      String(acc.expiresAt || ""),
      String(acc.projectId || "aicode-consumers"),
      buildExtraJson(acc, ACCOUNT_COLS),
      nowMs
    );
  }
}

function migrateProfilesAndSettings(db, profData, nowMs) {
  if (!profData) return;
  if (profData.settings && typeof profData.settings === "object") {
    if (db.prepare("SELECT COUNT(*) AS cnt FROM settings").get().cnt === 0) {
      const insSet = db.prepare("INSERT OR IGNORE INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)");
      for (const [k, v] of Object.entries(profData.settings)) {
        insSet.run(String(k), JSON.stringify(v), nowMs);
      }
    }
  }
  if (Array.isArray(profData.profiles) && db.prepare("SELECT COUNT(*) AS cnt FROM profiles").get().cnt === 0) {
    const insProf = db.prepare(`
      INSERT OR REPLACE INTO profiles (
        id, email, name, sort_order, enabled, data_dir, created_at,
        quota_5h_val, quota_5h, quota_5h_valid, quota_5h_reset,
        quota_weekly_val, quota_weekly, quota_weekly_valid, quota_weekly_reset,
        quota_timestamp, extra_json, updated_at
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `);
    profData.profiles.forEach((p, idx) => {
      if (!p || typeof p !== "object") return;
      const email = String(p.email || p.name || "").trim();
      const profId = String(p.id || email || `prof_${idx + 1}`).trim();
      const sortOrder = typeof p.order === "number" ? p.order : (idx + 1);
      insProf.run(
        profId, email, String(p.name || email || ""), sortOrder,
        p.enabled !== false ? 1 : 0, String(p.data_dir || ""), String(p.created_at || ""),
        parseInt(p.quota_5h_val, 10) || 0, String(p.quota_5h || "--"), p.quota_5h_valid ? 1 : 0, String(p.quota_5h_reset || ""),
        parseInt(p.quota_weekly_val, 10) || 0, String(p.quota_weekly || "--"), p.quota_weekly_valid ? 1 : 0, String(p.quota_weekly_reset || ""),
        parseInt(p.quota_timestamp, 10) || 0, buildExtraJson(p, PROFILE_COLS), nowMs
      );
    });
  }
}

function migrateMetricsAndState(db, tmData, rsData, nowMs) {
  if (tmData) {
    const life = tmData.lifetime || {};
    const curLife = db.prepare("SELECT requests, total, sent FROM token_metrics_lifetime WHERE id = 1").get();
    if (curLife && curLife.requests === 0 && curLife.total === 0 && curLife.sent === 0) {
      db.prepare(`
        UPDATE token_metrics_lifetime
        SET sent = ?, received = ?, cached = ?, total = ?, requests = ?, updated_at = ?
        WHERE id = 1
      `).run(
        parseInt(life.sent, 10) || 0,
        parseInt(life.received, 10) || 0,
        parseInt(life.cached, 10) || 0,
        parseInt(life.total, 10) || 0,
        parseInt(life.requests, 10) || 0,
        nowMs
      );
    }
    if (tmData.hourly && typeof tmData.hourly === "object" && db.prepare("SELECT COUNT(*) AS cnt FROM token_metrics_hourly").get().cnt === 0) {
      const insHourly = db.prepare(`
        INSERT OR IGNORE INTO token_metrics_hourly
          (bucket_hour, sent, received, cached, total, requests)
        VALUES (?, ?, ?, ?, ?, ?)
      `);
      for (const [hour, b] of Object.entries(tmData.hourly)) {
        if (b && typeof b === "object" && hour) {
          insHourly.run(
            String(hour),
            parseInt(b.s, 10) || 0,
            parseInt(b.r, 10) || 0,
            parseInt(b.c, 10) || 0,
            parseInt(b.t, 10) || 0,
            parseInt(b.n, 10) || 0
          );
        }
      }
    }
  }
  if (rsData) {
    db.prepare("INSERT OR IGNORE INTO rotator_state (id, state_json, updated_at) VALUES (1, ?, ?)")
      .run(JSON.stringify(rsData), nowMs);
  }
}

function migrateLegacyJson(db, configDir, legacyPaths = {}) {
  if (getMetaStmt(db, "json_migrated", "0") === "1") return;

  const paths = {
    accounts: legacyPaths.accounts || path.join(configDir, "accounts.json"),
    profiles: legacyPaths.profiles || path.join(configDir, "profiles.json"),
    token_metrics: legacyPaths.token_metrics || path.join(configDir, "token_metrics.json"),
    rotator_state: legacyPaths.rotator_state || path.join(configDir, "rotator_state.json")
  };

  const accData = loadJsonWithFallback(paths.accounts);
  const profData = loadJsonWithFallback(paths.profiles);
  const tmData = loadJsonWithFallback(paths.token_metrics);
  const rsData = loadJsonWithFallback(paths.rotator_state);
  const nowMs = Date.now();

  db.exec("BEGIN IMMEDIATE;");
  try {
    if (getMetaStmt(db, "json_migrated", "0") === "1") {
      db.exec("ROLLBACK;");
      return;
    }
    migrateAccountsTable(db, accData, nowMs);
    migrateProfilesAndSettings(db, profData, nowMs);
    migrateMetricsAndState(db, tmData, rsData, nowMs);

    setMetaStmt(db, "schema_version", SCHEMA_VERSION);
    setMetaStmt(db, "json_migrated", "1");
    setMetaStmt(db, "logs_rev", "1");
    setMetaStmt(db, "config_rev", "1");
    setMetaStmt(db, "tokens_rev", "1");
    db.exec("COMMIT;");
  } catch (err) {
    try { db.exec("ROLLBACK;"); } catch (_) {}
    throw err;
  }

  archiveLegacyFiles(configDir, paths);
}

class ProxyDb {
  constructor(dbPath, configDir, legacyPaths = {}) {
    this.dbPath = dbPath;
    this.configDir = configDir || path.dirname(path.resolve(dbPath));
    fs.mkdirSync(this.configDir, { recursive: true });
    const isFresh = !fs.existsSync(this.dbPath) || fs.statSync(this.dbPath).size === 0;
    this.db = new DatabaseSync(this.dbPath);
    applySchema(this.db, isFresh);
    migrateLegacyJson(this.db, this.configDir, legacyPaths);
    this._stmts = {
      getMeta: this.db.prepare("SELECT value FROM meta WHERE key = ?"),
      setMeta: this.db.prepare(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value"
      ),
      insLog: this.db.prepare(`
        INSERT INTO logs (
          created_at, kind, tag, req_num, action, model, account_email,
          tokens_sent, tokens_recv, tokens_cached, details
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      `),
      updLogTokens: this.db.prepare(`
        UPDATE logs
        SET tokens_sent = ?, tokens_recv = ?, tokens_cached = ?,
            account_email = COALESCE(NULLIF(?, ''), account_email)
        WHERE id = ?
      `),
      getAccounts: this.db.prepare("SELECT * FROM accounts ORDER BY rowid ASC"),
      getProfiles: this.db.prepare("SELECT id, email, name, sort_order, enabled FROM profiles ORDER BY sort_order ASC, id ASC"),
      getSetting: this.db.prepare("SELECT value_json FROM settings WHERE key = ?"),
      getSettings: this.db.prepare("SELECT key, value_json FROM settings"),
      updAccToken: this.db.prepare(`
        UPDATE accounts
        SET access_token = ?, refresh_token = ?, expires_at = ?, updated_at = ?
        WHERE (id = ? AND id != '') OR LOWER(email) = LOWER(?)
      `),
      getRotatorState: this.db.prepare("SELECT state_json FROM rotator_state WHERE id = 1"),
      saveRotatorState: this.db.prepare(`
        INSERT INTO rotator_state (id, state_json, updated_at) VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at
      `)
    };
  }

  getMeta(key, fallback = "0") {
    const row = this._stmts.getMeta.get(key);
    return row ? String(row.value) : fallback;
  }

  _bumpRev(key) {
    const cur = parseInt(this.getMeta(key, "0"), 10);
    const nxt = Number.isFinite(cur) ? cur + 1 : 1;
    this._stmts.setMeta.run(key, String(nxt));
    return nxt;
  }

  insertLog({
    kind = "system",
    tag = "GENERAL",
    reqNum = null,
    action = "",
    model = "",
    accountEmail = "",
    tokensSent = null,
    tokensRecv = null,
    tokensCached = null,
    details = "",
    createdAt = null
  } = {}) {
    const ts = createdAt != null ? Number(createdAt) : Date.now();
    this.db.exec("BEGIN IMMEDIATE;");
    try {
      const info = this._stmts.insLog.run(
        ts,
        String(kind || "system"),
        String(tag || "GENERAL"),
        reqNum != null ? Number(reqNum) : null,
        String(action || ""),
        String(model || ""),
        String(accountEmail || ""),
        tokensSent != null ? Number(tokensSent) : null,
        tokensRecv != null ? Number(tokensRecv) : null,
        tokensCached != null ? Number(tokensCached) : null,
        String(details || "")
      );
      this._bumpRev("logs_rev");
      this.db.exec("COMMIT;");
      return Number(info.lastInsertRowid);
    } catch (err) {
      try { this.db.exec("ROLLBACK;"); } catch (_) {}
      throw err;
    }
  }

  updateLogTokens(logId, { sent = 0, received = 0, cached = 0 } = {}, accountEmail = "") {
    if (!logId) return false;
    this.db.exec("BEGIN IMMEDIATE;");
    try {
      const info = this._stmts.updLogTokens.run(
        Number(sent) || 0,
        Number(received) || 0,
        Number(cached) || 0,
        String(accountEmail || ""),
        Number(logId)
      );
      if (info.changes > 0) this._bumpRev("logs_rev");
      this.db.exec("COMMIT;");
      return info.changes > 0;
    } catch (err) {
      try { this.db.exec("ROLLBACK;"); } catch (_) {}
      return false;
    }
  }

  getAccounts() {
    return this._stmts.getAccounts.all().map(mapAccountRow);
  }

  getProfilesSummary() {
    return this._stmts.getProfiles.all().map((r) => ({
      id: r.id,
      email: r.email,
      name: r.name,
      order: r.sort_order,
      enabled: Boolean(r.enabled)
    }));
  }

  getSetting(key, defaultValue = null) {
    const row = this._stmts.getSetting.get(String(key));
    if (!row) return defaultValue;
    try {
      return JSON.parse(row.value_json);
    } catch (_) {
      return defaultValue;
    }
  }

  getAllSettings() {
    const out = {};
    for (const row of this._stmts.getSettings.all()) {
      try {
        out[row.key] = JSON.parse(row.value_json);
      } catch (_) {}
    }
    return out;
  }

  updateAccountToken(account) {
    if (!account || !account.accessToken) return false;
    const expiresIso = typeof account.expiresAt === "number"
      ? new Date(account.expiresAt).toISOString()
      : String(account.expiresAt || "");
    const nowMs = Date.now();
    this.db.exec("BEGIN IMMEDIATE;");
    try {
      const info = this._stmts.updAccToken.run(
        String(account.accessToken),
        String(account.refreshToken || ""),
        expiresIso,
        nowMs,
        String(account.id || ""),
        String(account.email || "")
      );
      this.db.exec("COMMIT;");
      return info.changes > 0;
    } catch (err) {
      try { this.db.exec("ROLLBACK;"); } catch (_) {}
      return false;
    }
  }

  upsertAuthorizedAccount(accountData, profileData) {
    const nowMs = Date.now();
    this.db.exec("BEGIN IMMEDIATE;");
    try {
      const existingAcc = this.db.prepare(
        "SELECT id, extra_json FROM accounts WHERE LOWER(email) = LOWER(?)"
      ).get(String(accountData.email || ""));
      const accId = accountData.id || existingAcc?.id || crypto.randomUUID();
      let accExtra = "{}";
      if (existingAcc?.extra_json) accExtra = existingAcc.extra_json;

      this.db.prepare(`
        INSERT INTO accounts
          (id, email, name, access_token, refresh_token, expires_at, project_id, extra_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(email) DO UPDATE SET
          name = excluded.name,
          access_token = excluded.access_token,
          refresh_token = COALESCE(NULLIF(excluded.refresh_token, ''), accounts.refresh_token),
          expires_at = excluded.expires_at,
          project_id = excluded.project_id,
          updated_at = excluded.updated_at
      `).run(
        String(accId),
        String(accountData.email),
        String(accountData.name || accountData.email),
        String(accountData.accessToken || ""),
        String(accountData.refreshToken || ""),
        String(accountData.expiresAt || ""),
        String(accountData.projectId || "aicode-consumers"),
        accExtra,
        nowMs
      );

      if (profileData) {
        const existingProf = this.db.prepare(
          "SELECT id FROM profiles WHERE LOWER(email) = LOWER(?) OR LOWER(name) = LOWER(?)"
        ).get(String(accountData.email), String(accountData.email));
        if (existingProf) {
          this.db.prepare(`
            UPDATE profiles SET email = ?, name = ?, enabled = 1, updated_at = ?
            WHERE id = ?
          `).run(String(accountData.email), String(accountData.email), nowMs, existingProf.id);
        } else {
          const maxOrd = this.db.prepare("SELECT COALESCE(MAX(sort_order), 0) AS m FROM profiles").get().m;
          this.db.prepare(`
            INSERT OR REPLACE INTO profiles (
              id, email, name, sort_order, enabled, data_dir, created_at,
              quota_5h_val, quota_5h, quota_5h_valid, quota_5h_reset,
              quota_weekly_val, quota_weekly, quota_weekly_valid, quota_weekly_reset,
              quota_timestamp, extra_json, updated_at
            ) VALUES (?, ?, ?, ?, 1, ?, ?, 0, '--', 0, '', 0, '--', 0, '', 0, '{}', ?)
          `).run(
            String(profileData.id),
            String(profileData.email),
            String(profileData.name || profileData.email),
            Number(maxOrd) + 1,
            String(profileData.data_dir || ""),
            String(profileData.created_at || ""),
            nowMs
          );
        }
      }

      this._bumpRev("config_rev");
      this.db.exec("COMMIT;");
    } catch (err) {
      try { this.db.exec("ROLLBACK;"); } catch (_) {}
      throw err;
    }
  }

  recordTokens(metrics) {
    if (!metrics || typeof metrics !== "object") return;
    const sent = Number(metrics.sent) || 0;
    const received = Number(metrics.received) || 0;
    const cached = Number(metrics.cached) || 0;
    const total = Number(metrics.total) || (sent + received);
    const nowMs = Date.now();
    const bucketHour = new Date(nowMs).toISOString().slice(0, 13) + ":00:00Z";
    const cutoffIso = new Date(nowMs - 31 * 86400 * 1000).toISOString().slice(0, 13) + ":00:00Z";

    this.db.exec("BEGIN IMMEDIATE;");
    try {
      this.db.prepare(`
        UPDATE token_metrics_lifetime
        SET sent = sent + ?, received = received + ?, cached = cached + ?,
            total = total + ?, requests = requests + 1, updated_at = ?
        WHERE id = 1
      `).run(sent, received, cached, total, nowMs);

      this.db.prepare(`
        INSERT INTO token_metrics_hourly (bucket_hour, sent, received, cached, total, requests)
        VALUES (?, ?, ?, ?, ?, 1)
        ON CONFLICT(bucket_hour) DO UPDATE SET
          sent = sent + excluded.sent,
          received = received + excluded.received,
          cached = cached + excluded.cached,
          total = total + excluded.total,
          requests = requests + 1
      `).run(bucketHour, sent, received, cached, total);

      this.db.prepare("DELETE FROM token_metrics_hourly WHERE bucket_hour < ?").run(cutoffIso);
      this._bumpRev("tokens_rev");
      this.db.exec("COMMIT;");
    } catch (err) {
      try { this.db.exec("ROLLBACK;"); } catch (_) {}
      throw err;
    }
  }

  loadTokenMetrics() {
    const life = this.db.prepare(
      "SELECT sent, received, cached, total, requests FROM token_metrics_lifetime WHERE id = 1"
    ).get();
    const hourlyRows = this.db.prepare(
      "SELECT bucket_hour, sent, received, cached, total, requests FROM token_metrics_hourly"
    ).all();
    const hourly = {};
    for (const r of hourlyRows) {
      hourly[r.bucket_hour] = { s: r.sent, r: r.received, c: r.cached, t: r.total, n: r.requests };
    }
    return {
      lifetime: life
        ? { sent: life.sent, received: life.received, cached: life.cached, total: life.total, requests: life.requests }
        : { sent: 0, received: 0, cached: 0, total: 0, requests: 0 },
      hourly
    };
  }

  getRotatorState() {
    const row = this._stmts.getRotatorState.get();
    if (!row) return null;
    try {
      const parsed = JSON.parse(row.state_json);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_) {
      return null;
    }
  }

  saveRotatorState(stateObj) {
    if (!stateObj || typeof stateObj !== "object") return false;
    try {
      this._stmts.saveRotatorState.run(JSON.stringify(stateObj), Date.now());
      return true;
    } catch (_) {
      return false;
    }
  }

  pruneLogs(retentionDays = null, maxRows = MAX_LOG_ROWS) {
    const days = retentionDays != null
      ? Math.max(1, parseInt(retentionDays, 10) || 30)
      : Math.max(1, parseInt(this.getSetting("log_retention_days", 30), 10) || 30);
    const cutoffMs = Date.now() - days * 86400 * 1000;
    let pruned = 0;
    this.db.exec("BEGIN IMMEDIATE;");
    try {
      const r1 = this.db.prepare("DELETE FROM logs WHERE created_at < ?").run(cutoffMs);
      pruned += r1.changes || 0;
      if (maxRows > 0) {
        const r2 = this.db.prepare(
          "DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY created_at DESC, id DESC LIMIT ?)"
        ).run(Number(maxRows));
        pruned += r2.changes || 0;
      }
      if (pruned > 0) this._bumpRev("logs_rev");
      this.db.exec("COMMIT;");
    } catch (err) {
      try { this.db.exec("ROLLBACK;"); } catch (_) {}
      return 0;
    }
    if (pruned > 0) {
      try {
        this.db.exec("PRAGMA incremental_vacuum(200); PRAGMA wal_checkpoint(PASSIVE);");
      } catch (_) {}
    }
    return pruned;
  }

  close() {
    try {
      this.db.exec("PRAGMA wal_checkpoint(TRUNCATE);");
    } catch (_) {}
    try {
      this.db.close();
    } catch (_) {}
  }
}

function getDb(dbPath, configDir = null, legacyPaths = {}) {
  const resolved = path.resolve(dbPath);
  if (!_instances.has(resolved)) {
    _instances.set(resolved, new ProxyDb(resolved, configDir, legacyPaths));
  }
  return _instances.get(resolved);
}

function closeDb(dbPath = null) {
  if (dbPath) {
    const resolved = path.resolve(dbPath);
    const inst = _instances.get(resolved);
    if (inst) {
      inst.close();
      _instances.delete(resolved);
    }
    return;
  }
  for (const [k, inst] of _instances.entries()) {
    inst.close();
    _instances.delete(k);
  }
}

module.exports = {
  SCHEMA_VERSION,
  MAX_LOG_ROWS,
  ProxyDb,
  getDb,
  closeDb
};
