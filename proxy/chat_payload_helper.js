/**
 * Chat Payload & Endpoint Helper for Antigravity Proxy.
 * Extracts model information, rewrites request payloads, and handles error response parsing.
 */

const zlib = require("node:zlib");

const _DECOMPRESSORS = {
  gzip: zlib.gunzipSync,
  deflate: zlib.inflateSync,
  br: zlib.brotliDecompressSync,
  ...(typeof zlib.zstdDecompressSync === "function" ? { zstd: zlib.zstdDecompressSync } : {})
};

const _COMPRESSORS = {
  gzip: zlib.gzipSync,
  deflate: zlib.deflateSync,
  br: zlib.brotliCompressSync,
  ...(typeof zlib.zstdCompressSync === "function" ? { zstd: zlib.zstdCompressSync } : {})
};

function _normalizeEncoding(raw) {
  const first = String(raw || "").split(",")[0].trim().toLowerCase();
  if (!first || first === "identity") return "";
  return first === "x-gzip" ? "gzip" : first;
}

function _sniffCompression(buf) {
  if (!Buffer.isBuffer(buf) || buf.length < 2) return "";
  if (buf[0] === 0x1f && buf[1] === 0x8b) return "gzip";
  if (buf.length >= 4 && buf[0] === 0x28 && buf[1] === 0xb5 && buf[2] === 0x2f && buf[3] === 0xfd) return "zstd";
  if (buf[0] === 0x78 && (buf[1] === 0x01 || buf[1] === 0x5e || buf[1] === 0x9c || buf[1] === 0xda)) return "deflate";
  return "";
}

function _decompressBuffer(buf, encoding) {
  if (!encoding) return buf;
  const fn = _DECOMPRESSORS[encoding];
  if (!fn) return null;
  try {
    return fn(buf);
  } catch (_) {
    if (encoding === "deflate") {
      try { return zlib.inflateRawSync(buf); } catch (_) {}
    }
    return null;
  }
}

function _isConnectFrame(buf, headers = {}) {
  if (!Buffer.isBuffer(buf) || buf.length < 5 || (buf[0] !== 0 && buf[0] !== 1)) return false;
  if (buf.readUInt32BE(1) + 5 !== buf.length) return false;
  const ct = String(headers?.["content-type"] || "").toLowerCase();
  if (ct.startsWith("application/connect+")) return true;
  if (buf.length === 5) return false;
  const next = buf[5];
  return (buf[0] === 1 && next === 0x1f) || next === 0x7b || next === 0x5b;
}

function decodeRequestBody(body, headers = {}) {
  if (!body) return { json: null, encoding: "", connectFramed: false, buffer: null };
  if (!Buffer.isBuffer(body)) {
    return { json: typeof body === "object" ? body : null, encoding: "", connectFramed: false, buffer: null };
  }

  const hdrs = headers || {};
  const connectFramed = _isConnectFrame(body, hdrs);
  const payload = connectFramed ? body.subarray(5) : body;
  const explicitEnc = _normalizeEncoding(
    connectFramed ? (hdrs["connect-content-encoding"] || hdrs["content-encoding"]) : hdrs["content-encoding"]
  );
  const encoding = explicitEnc || _sniffCompression(payload) || (connectFramed && body[0] === 1 ? "gzip" : "");
  const decoded = _decompressBuffer(payload, encoding);
  if (!decoded) return { json: null, encoding, connectFramed, buffer: null };

  let json = null;
  try {
    const parsed = JSON.parse(decoded.toString("utf8"));
    if (parsed && typeof parsed === "object") json = parsed;
  } catch (_) {}
  return { json, encoding, connectFramed, buffer: decoded };
}

function encodeRequestBody(plainBuffer, meta = {}) {
  if (!Buffer.isBuffer(plainBuffer)) return plainBuffer;
  let out = plainBuffer;
  if (meta?.encoding) {
    const fn = _COMPRESSORS[meta.encoding];
    if (!fn) return null;
    try {
      out = fn(plainBuffer);
    } catch (_) {
      return null;
    }
  }
  if (meta?.connectFramed) {
    const frame = Buffer.allocUnsafe(5 + out.length);
    frame[0] = meta.encoding ? 1 : 0;
    frame.writeUInt32BE(out.length, 1);
    out.copy(frame, 5);
    return frame;
  }
  return out;
}

function isAiChatEndpoint(url) {
  if (!url) return false;
  return (
    url.includes(":generateContent") ||
    url.includes(":streamGenerateContent") ||
    url.includes(":generateChat") ||
    url.includes(":streamGenerateChat") ||
    url.includes(":generateCode") ||
    url.includes(":streamGenerateCode") ||
    url.includes(":completeCode") ||
    url.includes(":streamCompleteCode") ||
    url.includes(":suggestCode") ||
    url.includes(":streamSuggestCode") ||
    url.includes(":inlineCode") ||
    url.includes(":streamInlineCode") ||
    url.includes(":predict") ||
    url.includes(":streamPredict") ||
    url.includes("/models/")
  );
}

function isStreamingEndpoint(urlPath) {
  if (!urlPath) return false;
  return urlPath.toLowerCase().includes("stream") || isAiChatEndpoint(urlPath);
}

function _normalizeModelValue(val) {
  return typeof val === "string" && val.trim() ? val.trim().replace(/^models\//, "").split(":")[0] : "";
}

function extractModelName(urlPath, body, headers = {}) {
  const { json } = decodeRequestBody(body, headers);
  if (json && typeof json === "object") {
    const candidates = [
      json.model,
      json.modelId,
      json.modelName,
      json.model_id,
      json.model_name,
      json.metadata?.model,
      json.metadata?.modelName,
      json.metadata?.modelId,
      json.requests?.[0]?.model,
      json.request?.model,
      json.request?.modelId,
      json.request?.request?.model
    ];
    for (const candidate of candidates) {
      const normalized = _normalizeModelValue(candidate);
      if (normalized) return normalized;
    }
  }

  if (urlPath) {
    const match = urlPath.match(/models\/([^/:?]+)/);
    if (match) return match[1];
  }

  return "";
}

function rewriteChatPayload(bodyBuffer, account, host = "", headers = {}) {
  if (!bodyBuffer || bodyBuffer.length === 0) return bodyBuffer;
  try {
    const decoded = decodeRequestBody(bodyBuffer, headers);
    const json = decoded.json;
    if (!json || typeof json !== "object" || Array.isArray(json)) return bodyBuffer;
    let modified = false;

    const isCloudCode = !host || host.includes("cloudcode");
    if (isCloudCode) {
      if (!json.project && account?.projectId) {
        json.project = account.projectId;
        modified = true;
      } else if (!json.project) {
        json.project = "aicode-consumers";
        modified = true;
      }

      if (json.metadata && typeof json.metadata === "object" && !Array.isArray(json.metadata)) {
        if (!json.metadata.ideVersion) {
          json.metadata.ideVersion = "2.24.0";
          modified = true;
        }
      }
    }

    if (!modified) return bodyBuffer;
    const encoded = encodeRequestBody(Buffer.from(JSON.stringify(json), "utf8"), decoded);
    return encoded || bodyBuffer;
  } catch (_) {
    return bodyBuffer;
  }
}

function readErrorBody(res, timeoutMs = 5000) {
  return new Promise((resolve) => {
    if (!res || res.destroyed || res.readableEnded) return resolve("");
    let settled = false;
    const chunks = [];
    const finish = (val) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(val);
    };
    const safeConcat = () => {
      try { return Buffer.concat(chunks).toString("utf8"); } catch { return ""; }
    };
    const timer = setTimeout(() => {
      try { res.destroy(); } catch (_) {}
      finish(safeConcat());
    }, timeoutMs);
    if (typeof timer.unref === "function") timer.unref();
    res.on("data", (chunk) => chunks.push(chunk));
    res.on("end", () => finish(safeConcat()));
    res.on("close", () => finish(safeConcat()));
    res.on("error", () => finish(""));
  });
}

const CLIENT_BUDGET_MS = 58000;
const MIN_FAILOVER_BUDGET_MS = 12000;
const LARGE_PROMPT_BYTE_THRESHOLD = 30000;
const MIN_LARGE_FAILOVER_BUDGET_MS = 25000;
const HOP_BY_HOP_HEADERS = [
  "connection", "proxy-connection", "keep-alive",
  "transfer-encoding", "Transfer-Encoding", "expect"
];

function computeTtfbTimeoutMs(attempt = 1, requestStartedAt = Date.now(), now = Date.now()) {
  const elapsed = Math.max(0, now - requestStartedAt);
  const remaining = Math.max(5000, CLIENT_BUDGET_MS - elapsed);
  if (attempt <= 1) return Math.min(45000, remaining);
  return Math.min(45000, remaining);
}

function hasFailoverBudget(requestStartedAt = Date.now(), bodyBuffer = null, now = Date.now()) {
  const remaining = CLIENT_BUDGET_MS - Math.max(0, now - requestStartedAt);
  if (bodyBuffer && bodyBuffer.length > LARGE_PROMPT_BYTE_THRESHOLD) {
    return remaining >= MIN_LARGE_FAILOVER_BUDGET_MS;
  }
  return remaining >= MIN_FAILOVER_BUDGET_MS;
}

function buildForwardHeaders(origHeaders = {}, host = "", account = null, finalBodyBuffer = null) {
  const userAgent = origHeaders["user-agent"] || (
    process.platform === "win32" ? "antigravity/2.24.0 win32/x64" : "antigravity/2.24.0 linux/x64"
  );
  const fwdHeaders = { ...origHeaders, "user-agent": userAgent };
  for (const h of HOP_BY_HOP_HEADERS) delete fwdHeaders[h];
  delete fwdHeaders["host"];
  fwdHeaders["host"] = host;
  if (!fwdHeaders["x-client-name"]) fwdHeaders["x-client-name"] = "antigravity";
  if (!fwdHeaders["x-client-version"]) fwdHeaders["x-client-version"] = "2.24.0";
  if (account && account.accessToken) {
    fwdHeaders["authorization"] = `Bearer ${account.accessToken}`;
  }
  if (finalBodyBuffer && finalBodyBuffer.length > 0) {
    fwdHeaders["content-length"] = finalBodyBuffer.length;
  }
  return fwdHeaders;
}

function create503AuthShieldPayload(originalStatus = 401, accountName = "") {
  return JSON.stringify({
    error: {
      code: 503,
      message: "Antigravity Proxy: Tat ca token dang duoc lam moi. Session an toan. Vui long thu lai."
    }
  });
}

function decompressPayload(buffer, encoding) {
  if (!Buffer.isBuffer(buffer)) return null;
  const enc = _normalizeEncoding(encoding);
  return enc ? _decompressBuffer(buffer, enc) : buffer;
}

const _STREAM_DECOMPRESSORS = {
  gzip: zlib.createGunzip,
  deflate: zlib.createInflate,
  br: zlib.createBrotliDecompress,
  ...(typeof zlib.createZstdDecompress === "function" ? { zstd: zlib.createZstdDecompress } : {})
};

function createDecompressorStream(encoding) {
  const enc = _normalizeEncoding(encoding);
  const factory = enc ? _STREAM_DECOMPRESSORS[enc] : null;
  return factory ? factory() : null;
}

module.exports = {
  CLIENT_BUDGET_MS,
  MIN_FAILOVER_BUDGET_MS,
  LARGE_PROMPT_BYTE_THRESHOLD,
  MIN_LARGE_FAILOVER_BUDGET_MS,
  isAiChatEndpoint,
  isStreamingEndpoint,
  decompressPayload,
  createDecompressorStream,
  decodeRequestBody,
  encodeRequestBody,
  extractModelName,
  rewriteChatPayload,
  rewriteRequestBody: rewriteChatPayload,
  readErrorBody,
  computeTtfbTimeoutMs,
  hasFailoverBudget,
  buildForwardHeaders,
  create503AuthShieldPayload
};
