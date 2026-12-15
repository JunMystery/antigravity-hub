#!/usr/bin/env node
/**
 * Antigravity Standalone Round Robin Token Rotator Proxy (Port: 20130)
 * Independent of 9router: Local SSL CA, Google OAuth PKCE, Epoch parsing,
 * Passthrough startup, Priority-based Round Robin, Instant Failover & auto-retry on 401.
 */

function getTimestampPrefix() {
  const d = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `[${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}]`;
}
const _origLog = console.log;
const _origWarn = console.warn;
const _origError = console.error;
console.log = (...args) => _origLog(getTimestampPrefix(), ...args);
console.warn = (...args) => _origWarn(getTimestampPrefix(), ...args);
console.error = (...args) => _origError(getTimestampPrefix(), ...args);

const http = require("node:http");
const https = require("node:https");
const net = require("node:net");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");

const { createLeafCertificate } = require("./cert_provider");
const { isAiChatEndpoint, executeGoogleChatRequest } = require("./chat_handler");
const { extractModelName } = require("./chat_payload_helper");
const { handleOAuthRoute, isAllowedControlRequest } = require("./oauth_handler");
const { AccountRotator } = require("./account_rotator");
const { buildLiveStatusPayload } = require("./account_routing");
const { buildRequestContext } = require("./model_rule_engine");
const { agentPool } = require("./agent_pool");
const { sessionAffinity } = require("./session_affinity");
const { destroyStream, attachConnectTunnelCleanup, handleClientError, isAllowedConnectTarget, createSafeConnectLookup } = require("./socket_cleanup");
const { getDb, closeDb } = require("./db");

const PROXY_PORT = 20130;
const MAX_CHAT_BODY_BYTES = 50 * 1024 * 1024;
const userHome = os.homedir();
const isWin = process.platform === "win32" && process.env.APPDATA;
const CONFIG_DIR = isWin ? path.join(process.env.APPDATA, "antigravity-launcher") : path.join(userHome, ".config", "antigravity-launcher");
const CERTS_DIR = path.join(CONFIG_DIR, "certs");
const LEGACY_CERTS_DIR = path.join(__dirname, "certs");
const ACCOUNTS_FILE = path.join(CONFIG_DIR, "accounts.json");
const PROFILES_FILE = path.join(CONFIG_DIR, "profiles.json");
const PROFILES_BASE_DIR = isWin ? path.join(process.env.APPDATA, "Antigravity-Profiles") : path.join(userHome, ".config", "Antigravity-Profiles");
const STATUS_FILE = path.join(CONFIG_DIR, "live_status.json");
const CMD_FILE = path.join(CONFIG_DIR, "proxy_cmd.json");
const ROTATOR_STATE_FILE = path.join(CONFIG_DIR, "rotator_state.json");
const DB_FILE = path.join(CONFIG_DIR, "antigravity.db");

const DEFAULT_CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com";
const DEFAULT_CLIENT_SECRET = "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";

const CONFIG = {
  GOOGLE_CLIENT_ID: process.env.GOOGLE_CLIENT_ID || DEFAULT_CLIENT_ID,
  GOOGLE_CLIENT_SECRET: process.env.GOOGLE_CLIENT_SECRET || DEFAULT_CLIENT_SECRET,
  CONFIG_DIR, DB_FILE, ACCOUNTS_FILE, PROFILES_FILE, ROTATOR_STATE_FILE
};

const proxyDb = getDb(DB_FILE, CONFIG_DIR, {
  accounts: ACCOUNTS_FILE,
  profiles: PROFILES_FILE,
  token_metrics: path.join(CONFIG_DIR, "token_metrics.json"),
  rotator_state: ROTATOR_STATE_FILE
});
proxyDb.pruneLogs();
setInterval(() => proxyDb.pruneLogs(), 6 * 60 * 60 * 1000).unref();

function writeLiveStatus(info) {
  try {
    fs.writeFileSync(STATUS_FILE, JSON.stringify(info, null, 2), "utf8");
  } catch (_) {}
}

function migrateLegacyCerts() {
  const targetCrt = path.join(CERTS_DIR, "ca.crt");
  const targetKey = path.join(CERTS_DIR, "ca.key");
  if (fs.existsSync(targetCrt) && fs.existsSync(targetKey)) return;
  const legacyCrt = path.join(LEGACY_CERTS_DIR, "ca.crt");
  const legacyKey = path.join(LEGACY_CERTS_DIR, "ca.key");
  if (fs.existsSync(legacyCrt) && fs.existsSync(legacyKey)) {
    fs.mkdirSync(CERTS_DIR, { recursive: true });
    fs.copyFileSync(legacyCrt, targetCrt);
    fs.copyFileSync(legacyKey, targetKey);
  }
}

console.log("[MITM-INIT] Khoi tao chung chi SSL cho *.googleapis.com...");
migrateLegacyCerts();
const leafCredentials = createLeafCertificate(CERTS_DIR);
console.log("[MITM-INIT] [OK] Chung chi SSL da san sang.");

const rotator = new AccountRotator(CONFIG);
rotator.loadState();
setInterval(() => rotator.loadState(false), 5000);
const curInitAcc = rotator.getCurrentAccount();
console.log(`[ROUND-ROBIN] Da nap ${rotator.accounts.length} tai khoan active (Khoi tao tai: [${curInitAcc?.email || "Chua co"}], nguong: ${rotator.requestsPerAccount} req/tai khoan).`);

function getRequestContext(sessionId = null, isSubagent = false, allocation = null) {
  return buildRequestContext(rotator, CONFIG, writeLiveStatus, sessionId, isSubagent, allocation);
}

const oauthContext = {
  config: CONFIG, proxyPort: PROXY_PORT, profilesFile: PROFILES_FILE, profilesBaseDir: PROFILES_BASE_DIR,
  loadState: () => rotator.loadState(), writeLiveStatus,
  get requestsPerAccount() { return rotator.requestsPerAccount; },
  get requestCount() { return rotator.requestCount; }
};

// Internal HTTPS Server for SSL Decryption
const internalHttpsServer = https.createServer(leafCredentials, (req, res) => {
  const reqUrl = req.url || "/";
  const isChat = isAiChatEndpoint(reqUrl);

  if (!isChat) {
    const rawHost = req.headers["host"] || "daily-cloudcode-pa.googleapis.com";
    const host = rawHost.split(":")[0];
    const fwdHeaders = { ...req.headers };
    delete fwdHeaders["host"];
    fwdHeaders["host"] = host;

    let activeGRes = null;

    const gReq = https.request({
      hostname: host, port: 443, path: reqUrl, method: req.method,
      headers: fwdHeaders, timeout: 30000
    }, (gRes) => {
      activeGRes = gRes;
      if (gRes.statusCode === 401) {
        console.warn(`[AUTH-SHIELD] [NON-CHAT] Upstream 401 on: ${reqUrl}. Forwarding status directly to client.`);
      }
      if (res.headersSent || res.destroyed || res.closed) {
        destroyStream(gRes);
        activeGRes = null;
        return;
      }
      res.writeHead(gRes.statusCode, gRes.headers);
      gRes.pipe(res);
      gRes.on("close", () => {
        activeGRes = null;
        if (!gRes.complete && !res.writableEnded && !res.destroyed) {
          res.destroy();
        }
      });
      gRes.on("end", () => { activeGRes = null; });
      gRes.on("error", () => {
        destroyStream(gRes);
        activeGRes = null;
        if (!res.writableEnded && !res.destroyed && !res.closed) res.end();
      });
    });

    gReq.on("timeout", () => {
      console.warn(`[NON-CHAT-TIMEOUT] Timeout 30s tren endpoint non-chat: ${reqUrl}`);
      try {
        proxyDb.insertLog({
          kind: "timeout",
          tag: "GENERAL",
          action: "Non-Chat Timeout (30s)",
          details: `${req.method} ${reqUrl}`
        });
      } catch (_) {}
      if (activeGRes) destroyStream(activeGRes);
      gReq.destroy(new Error("Non-chat request timeout"));
    });

    gReq.on("error", (e) => {
      if (activeGRes) destroyStream(activeGRes);
      if (!res.headersSent && !res.destroyed && !res.closed) {
        res.writeHead(502, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ error: "Bad Gateway", message: e.message }));
      } else if (!res.writableEnded && !res.destroyed && !res.closed) {
        res.end();
      }
    });

    res.on("close", () => {
      if (activeGRes) destroyStream(activeGRes);
      if (!gReq.destroyed) destroyStream(gReq);
    });

    req.on("error", () => {
      if (!gReq.destroyed) destroyStream(gReq);
    });
    req.pipe(gReq);
    return;
  }

  // AI Chat & Subagent requests
  const chunks = [];
  let totalBytes = 0;
  let abortedTooLarge = false;
  req.on("error", () => {
    if (!res.writableEnded && !res.destroyed) res.destroy();
  });
  req.on("data", (chunk) => {
    if (abortedTooLarge) return;
    totalBytes += chunk.length;
    if (totalBytes > MAX_CHAT_BODY_BYTES) {
      abortedTooLarge = true;
      chunks.length = 0;
      if (!res.headersSent && !res.destroyed && !res.closed) {
        res.writeHead(413, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ error: "Payload Too Large" }));
      }
      req.destroy();
      return;
    }
    chunks.push(chunk);
  });
  req.on("end", async () => {
    if (abortedTooLarge) return;
    const bodyBuffer = Buffer.concat(chunks);
    const rawHost = req.headers["host"] || "daily-cloudcode-pa.googleapis.com";
    const allocation = rotator.allocateAccountForRequest(reqUrl, rawHost, req.headers, bodyBuffer);
    const currentAcc = allocation.account;
    const isSub = allocation.isSubagent;
    const accName = currentAcc ? currentAcc.email : "UNKNOWN";
    const servedCount = allocation.servedCount;
    const reqThreshold = allocation.requestsPerAccount || rotator.requestsPerAccount;
    const reqNum = allocation.requestNumber;
    const tag = isSub ? "[SUBAGENT]" : "[MAIN]";
    const stickyFlag = allocation.isSticky ? "[STICKY] " : (allocation.isNewSubagent ? "[NEW-SUB] " : "");
    const modelName = allocation.modelName || extractModelName(reqUrl, bodyBuffer, req.headers);
    const modelTag = modelName ? `[MODEL: ${modelName}] ` : "";
    const lockTag = allocation.lockReason === "model_rule"
      ? `[RULE: ${allocation.matchedRule}] `
      : (allocation.lockReason === "pinned" ? "[PINNED] " : "");

    console.log(`[ROUND-ROBIN #${reqNum}] ${tag} ${stickyFlag}${lockTag}${req.method} ${modelTag}${reqUrl.split("?")[0]} -> [ACC: ${accName}] (${servedCount}/${reqThreshold} req)`);
    const cleanPath = reqUrl.split("?")[0];
    const epShort = cleanPath.split(":").pop().split("/").pop() || cleanPath;
    const actionLabel = modelName || `${req.method} ${epShort}`;
    let logId = null;
    try {
      logId = proxyDb.insertLog({
        kind: "request",
        tag: isSub ? "SUBAGENT" : "MAIN",
        reqNum,
        action: actionLabel,
        model: modelName || "",
        accountEmail: accName,
        details: `${stickyFlag}${lockTag}${req.method} ${cleanPath} (${servedCount}/${reqThreshold} req)`
      });
    } catch (_) {}
    allocation.logId = logId;

    writeLiveStatus(buildLiveStatusPayload(rotator, {
      active: true, account: currentAcc, account_email: accName,
      account_name: currentAcc?.name || accName, current_req: servedCount,
      requests_per_account: reqThreshold,
      total_requests: reqNum, endpoint: `${tag} ${reqUrl.split("?")[0]}`,
      method: req.method, status: "sending", model_routed: allocation.matchedRule || "",
      model_rule_strategy: allocation.ruleStrategy || ""
    }));

    executeGoogleChatRequest(currentAcc, bodyBuffer, reqUrl, req.method, req.headers, res, getRequestContext(allocation.sessionId, isSub, allocation))
      .catch((err) => {
        console.error(`[CHAT-HANDLER-ERR] Loi khong mong doi tren [${accName}]:`, err.message);
        try {
          proxyDb.insertLog({
            kind: "system",
            tag: isSub ? "SUBAGENT" : "MAIN",
            action: "Chat Handler Error",
            model: modelName || "",
            accountEmail: accName,
            details: err?.message || "Unexpected chat handler error"
          });
        } catch (_) {}
        if (!res.headersSent && !res.destroyed && !res.closed) {
          res.writeHead(502, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: "Bad Gateway", message: err.message }));
        } else if (!res.writableEnded && !res.destroyed) {
          res.destroy();
        }
      });
  });
});
internalHttpsServer.requestTimeout = 0;
internalHttpsServer.on("clientError", handleClientError);

function checkCmdFile() {
  if (fs.existsSync(CMD_FILE)) {
    try {
      const content = fs.readFileSync(CMD_FILE, "utf8").trim();
      fs.unlinkSync(CMD_FILE);
      if (content) {
        const cmdObj = JSON.parse(content);
        if (cmdObj.cmd) rotator.handleCommand(cmdObj.cmd, null, writeLiveStatus, cmdObj);
      }
    } catch (_) {}
  }
}
setInterval(checkCmdFile, 500);

// Proxy HTTP Server (handles CONNECT tunnels, Control API & OAuth callback)
const proxyServer = http.createServer(async (req, res) => {
  try {
    const isOAuth = await handleOAuthRoute(req, res, oauthContext);
    if (isOAuth) return;

    const parsedUrl = new URL(req.url, `http://${req.headers.host || "127.0.0.1"}`);
    if (parsedUrl.pathname === "/_proxy_action") {
      if (!isAllowedControlRequest(req, PROXY_PORT)) {
        res.writeHead(403, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ success: false, error: "Forbidden" }));
        return;
      }
      const params = Object.fromEntries(parsedUrl.searchParams.entries());
      if (params.cmd === "shutdown") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ success: true, status: "stopping" }), () => {
          setImmediate(gracefulShutdown);
        });
        return;
      }
      rotator.handleCommand(params.cmd, res, writeLiveStatus, params);
      return;
    }
  } catch (_) {}
  res.writeHead(200, { "Content-Type": "text/plain" });
  res.end("Antigravity Standalone Round Robin Proxy is running.\n");
});

const safeConnectLookup = createSafeConnectLookup();

proxyServer.on("connect", (req, clientSocket, head) => {
  const rawAuthority = String(req.url || "");
  const colonIdx = rawAuthority.lastIndexOf(":");
  const hasPort = colonIdx > rawAuthority.lastIndexOf("]");
  const rawHost = hasPort ? rawAuthority.slice(0, colonIdx) : rawAuthority;
  const targetHost = rawHost.replace(/^\[|\]$/g, "");
  const port = hasPort ? (parseInt(rawAuthority.slice(colonIdx + 1), 10) || 443) : 443;

  if (!isAllowedConnectTarget(targetHost, port)) {
    try {
      clientSocket.end("HTTP/1.1 403 Forbidden\r\n\r\n");
    } catch (_) {}
    if (!clientSocket.destroyed) clientSocket.destroy();
    return;
  }

  const isTargetAiHost = /^[a-z0-9.-]*(?:cloudcode|cloudaicompanion|generativelanguage)[a-z0-9.-]*\.googleapis\.com$/i.test(targetHost);

  if (isTargetAiHost) {
    clientSocket.write("HTTP/1.1 200 Connection Established\r\n\r\n");
    if (head && head.length > 0) clientSocket.unshift(head);
    internalHttpsServer.emit("connection", clientSocket);
    return;
  }

  const serverSocket = net.connect({ port, host: targetHost, lookup: safeConnectLookup }, () => {
    clientSocket.write("HTTP/1.1 200 Connection Established\r\n\r\n");
    serverSocket.write(head);
    serverSocket.pipe(clientSocket);
    clientSocket.pipe(serverSocket);
  });
  attachConnectTunnelCleanup(clientSocket, serverSocket);
});
proxyServer.on("clientError", handleClientError);
proxyServer.on("error", (err) => {
  try {
    proxyDb.insertLog({
      kind: "system",
      tag: "GENERAL",
      action: "Proxy Start Failed",
      details: err && err.message ? String(err.message).slice(0, 500) : String(err)
    });
  } catch (_) {}
  cleanupOnExit();
  process.exit(1);
});

proxyServer.listen(PROXY_PORT, "127.0.0.1", () => {
  const initAcc = rotator.getCurrentAccount() || rotator.accounts[0];
  writeLiveStatus(buildLiveStatusPayload(rotator, {
    account: initAcc,
    account_email: initAcc?.email || "San sang",
    account_name: initAcc?.name || initAcc?.email || "San sang"
  }));

  console.log(`\n============================================================`);
  console.log(`[PROXY] Antigravity Standalone Round Robin Proxy dang chay (Port ${PROXY_PORT})`);
  console.log(`   Tai khoan tham gia: ${rotator.accounts.length} accounts`);
  console.log(`   Tai khoan hien tai: ${initAcc?.email || "None"} (${rotator.currentAccRequestsServed}/${rotator.requestsPerAccount} req)`);
  console.log(`   Nguong chuyen doi: ${rotator.requestsPerAccount} request/tai khoan`);
  console.log(`   Socket Pool: Dedicated Per-Account HTTPS Agent active`);
  console.log(`============================================================\n`);
});

let isShuttingDown = false;

function cleanupOnExit() {
  if (isShuttingDown) return;
  isShuttingDown = true;
  rotator.saveRotatorState();
  agentPool.clearAllAgents();
  closeDb();
}

function gracefulShutdown() {
  cleanupOnExit();
  process.exit(0);
}

process.on("uncaughtException", (err) => {
  try {
    proxyDb.insertLog({
      kind: "system",
      tag: "GENERAL",
      action: "Proxy Exception",
      details: err && err.stack ? String(err.stack).slice(0, 500) : String(err)
    });
  } catch (_) {}
  gracefulShutdown();
});
process.on("unhandledRejection", (reason) => {
  try {
    proxyDb.insertLog({
      kind: "system",
      tag: "GENERAL",
      action: "Unhandled Rejection",
      details: String(reason).slice(0, 500)
    });
  } catch (_) {}
});
process.on("SIGINT", gracefulShutdown);
process.on("SIGTERM", gracefulShutdown);
process.on("exit", cleanupOnExit);
