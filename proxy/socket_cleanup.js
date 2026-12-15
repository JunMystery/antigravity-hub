/**
 * Centralized socket and stream cleanup helpers for Antigravity Proxy.
 * Provides symmetrical destruction for HTTP streams, TCP tunnels, and client disconnects.
 */

const dns = require("node:dns");
const net = require("node:net");

function destroyStream(stream) {
  if (!stream || stream.destroyed) return;
  try {
    if (typeof stream.unpipe === "function") stream.unpipe();
  } catch (_) {}
  try {
    stream.destroy();
  } catch (_) {}
}

function attachClientCloseHandler({ clientRes, gReq, getActiveGRes, safeEndSession, onAbort, accName }) {
  if (!clientRes) return () => {};
  const onClose = () => {
    if (!clientRes.writableEnded) {
      if (typeof onAbort === "function") onAbort();
      console.log(`[CLIENT-ABORT] Client IDE da dong ket noi som. Huy socket upstream cho [${accName || "UNKNOWN"}]`);
      if (typeof getActiveGRes === "function") {
        destroyStream(getActiveGRes());
      }
      if (gReq && !gReq.destroyed) {
        destroyStream(gReq);
      }
      if (typeof safeEndSession === "function") {
        safeEndSession();
      }
    }
  };
  clientRes.on("close", onClose);
  return () => {
    clientRes.removeListener("close", onClose);
  };
}

function attachConnectTunnelCleanup(clientSocket, serverSocket) {
  let isCleaned = false;
  function cleanup() {
    if (isCleaned) return;
    isCleaned = true;
    if (clientSocket && !clientSocket.destroyed) clientSocket.destroy();
    if (serverSocket && !serverSocket.destroyed) serverSocket.destroy();
  }

  clientSocket.on("close", cleanup);
  clientSocket.on("end", cleanup);
  clientSocket.on("error", () => cleanup());

  serverSocket.on("close", cleanup);
  serverSocket.on("end", cleanup);
  serverSocket.on("error", () => {
    if (clientSocket && !clientSocket.destroyed && clientSocket.writable) {
      try {
        clientSocket.write("HTTP/1.1 502 Bad Gateway\r\n\r\n");
      } catch (_) {}
    }
    cleanup();
  });
}

function handleClientError(err, socket) {
  if (!socket) return;
  if (err && (err.code === "ECONNRESET" || !socket.writable)) {
    socket.destroy(err);
    return;
  }
  try {
    socket.end("HTTP/1.1 400 Bad Request\r\n\r\n");
  } catch (_) {
    socket.destroy();
  }
}

function isSocketResetError(err) {
  if (!err) return false;
  const msg = (err.message || "").toLowerCase();
  const code = (err.code || "").toUpperCase();
  return (
    msg.includes("socket hang up") ||
    msg.includes("econnreset") ||
    code === "ECONNRESET" ||
    code === "EPIPE" ||
    code === "ETIMEDOUT"
  );
}

function isPrivateIpv4Octets(a, b, c, d) {
  if ([a, b, c, d].some((n) => !Number.isInteger(n) || n < 0 || n > 255)) {
    return true;
  }
  return (
    a === 0 ||
    a === 10 ||
    (a === 100 && b >= 64 && b <= 127) ||
    a === 127 ||
    (a === 169 && b === 254) ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    a >= 224
  );
}

function parseIpv6Groups(ip) {
  let addr = ip;
  const lastColon = addr.lastIndexOf(":");
  if (lastColon !== -1 && addr.includes(".")) {
    const ipv4Tail = addr.slice(lastColon + 1);
    if (!net.isIPv4(ipv4Tail)) return null;
    const octets = ipv4Tail.split(".").map(Number);
    const hi = ((octets[0] << 8) | octets[1]).toString(16);
    const lo = ((octets[2] << 8) | octets[3]).toString(16);
    addr = `${addr.slice(0, lastColon)}:${hi}:${lo}`;
  }
  const halves = addr.split("::");
  if (halves.length > 2) return null;
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  const missing = halves.length === 2 ? 8 - (left.length + right.length) : 0;
  if ((halves.length === 1 && left.length !== 8) || missing < 0) return null;
  const parts = halves.length === 2
    ? [...left, ...Array(missing).fill("0"), ...right]
    : left;
  if (parts.length !== 8) return null;
  const groups = parts.map((p) => (/^[0-9a-f]{1,4}$/.test(p) ? parseInt(p, 16) : -1));
  return groups.some((g) => g < 0) ? null : groups;
}

function isPrivateOrLoopbackHost(rawHost) {
  const host = String(rawHost || "")
    .replace(/^\[|\]$/g, "")
    .trim()
    .toLowerCase()
    .replace(/%.*$/, "")
    .replace(/\.+$/, "");
  if (!host || host === "localhost" || host.endsWith(".localhost")) {
    return true;
  }
  if (net.isIPv4(host)) {
    const [a, b, c, d] = host.split(".").map(Number);
    return isPrivateIpv4Octets(a, b, c, d);
  }
  if (net.isIPv6(host)) {
    const g = parseIpv6Groups(host);
    if (!g) return true;
    const headZero = g[0] === 0 && g[1] === 0 && g[2] === 0 && g[3] === 0 && g[4] === 0;
    // Unspecified (::) and loopback (::1)
    if (headZero && g[5] === 0 && g[6] === 0 && g[7] <= 1) {
      return true;
    }
    // IPv4-mapped (::ffff:0:0/96) and IPv4-compatible (::/96)
    if (headZero && (g[5] === 0xffff || g[5] === 0)) {
      return isPrivateIpv4Octets(g[6] >> 8, g[6] & 0xff, g[7] >> 8, g[7] & 0xff);
    }
    // ULA (fc00::/7), link-local (fe80::/10), multicast (ff00::/8)
    return (g[0] & 0xfe00) === 0xfc00 || (g[0] & 0xffc0) === 0xfe80 || (g[0] & 0xff00) === 0xff00;
  }
  return false;
}

function isAllowedConnectTarget(rawHost, port) {
  return port === 443 && !isPrivateOrLoopbackHost(rawHost);
}

function createSafeConnectLookup(resolver = dns.lookup) {
  return function safeConnectLookup(hostname, options, callback) {
    let opts = options;
    let cb = callback;
    if (typeof opts === "function") {
      cb = opts;
      opts = {};
    }
    return resolver(hostname, opts, (err, address, family) => {
      if (err) return cb(err);
      if (Array.isArray(address)) {
        const blocked = address.find((entry) => entry && isPrivateOrLoopbackHost(entry.address));
        if (blocked || address.length === 0) {
          const blockedErr = new Error(`Blocked private or loopback address: ${blocked ? blocked.address : hostname}`);
          blockedErr.code = "EACCES";
          return cb(blockedErr);
        }
        return cb(null, address);
      }
      if (isPrivateOrLoopbackHost(address)) {
        const blockedErr = new Error(`Blocked private or loopback address: ${address}`);
        blockedErr.code = "EACCES";
        return cb(blockedErr);
      }
      return cb(null, address, family);
    });
  };
}

module.exports = {
  destroyStream,
  attachClientCloseHandler,
  attachConnectTunnelCleanup,
  handleClientError,
  isSocketResetError,
  isPrivateOrLoopbackHost,
  isAllowedConnectTarget,
  createSafeConnectLookup
};
