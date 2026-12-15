# -*- coding: utf-8 -*-
"""Regression tests for all 13 security, reliability, CLI, proxy, and backup audit fixes."""

import json
import os
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.abspath("launcher"))

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_node(code: str) -> dict:
    res = subprocess.run(
        ["node", "-e", code],
        cwd=REPO_DIR,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [line.strip() for line in res.stdout.strip().splitlines() if line.strip()]
    return json.loads(lines[-1])


class TestAuditFixes(unittest.TestCase):
    def test_ssl_context_enforces_certificate_and_hostname_verification(self):
        from launcher_quota_fetcher import get_ssl_context

        ctx = get_ssl_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_launch_profile_uses_custom_binary_from_settings(self):
        import launcher_paths
        import launcher_storage
        import launcher_proxy

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            fake_bin = os.path.join(tmp_dir, "custom_antigravity.exe")
            with open(fake_bin, "wb") as f:
                f.write(b"stub")

            with patch.object(launcher_paths, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_paths, "DB_FILE", db_path), \
                 patch.object(launcher_storage, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_storage, "DB_FILE", db_path):
                launcher_storage.save_data({
                    "settings": {"app_binary": fake_bin, "ide_binary": fake_bin},
                    "profiles": [{"id": "p1", "email": "u1@test.com", "enabled": True, "order": 1}],
                })
                launched = []

                class _FakeProc:
                    pid = 9999

                def _fake_popen(cmd, **kwargs):
                    launched.append(cmd)
                    return _FakeProc()

                with patch.object(launcher_proxy, "ensure_proxy_running"), \
                     patch.object(launcher_proxy, "register_launched_pid") as mock_reg, \
                     patch.object(launcher_proxy.subprocess, "Popen", side_effect=_fake_popen):
                    ok = launcher_proxy.launch_profile(os.path.join(tmp_dir, "prof1"), target="app", use_proxy=False)

                self.assertTrue(ok)
                mock_reg.assert_called_once_with(9999)
                self.assertTrue(launched)
                self.assertEqual(launched[0][0], fake_bin)

    def test_cli_refresh_quota_toggle_and_delete_last_account(self):
        import launcher_cli
        import launcher_paths
        import launcher_storage

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            with patch.object(launcher_paths, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_paths, "DB_FILE", db_path), \
                 patch.object(launcher_storage, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_storage, "DB_FILE", db_path):
                launcher_storage.save_accounts([{"id": "a1", "email": "u1@test.com", "accessToken": "tok1"}])
                launcher_storage.save_data({
                    "settings": {"requests_per_account": 1},
                    "profiles": [{"id": None, "email": "u1@test.com", "name": None, "enabled": True, "order": 1}],
                })

                base_args = {
                    "backup": None, "restore": None, "install_cert": False,
                    "start_proxy": False, "stop_proxy": False, "refresh_quota": False,
                    "list": False, "requests_per_account": None, "toggle": None,
                    "add": None, "delete": None, "launch": None, "add_google": False,
                    "proxy": None,
                }

                # 1. --refresh-quota with 8-tuple
                args_q = SimpleNamespace(**{**base_args, "refresh_quota": True})
                with patch.object(
                    launcher_cli, "fetch_single_account_quota",
                    return_value=(80, "80%", True, "Reset in 02:00", 90, "90%", True, "Reset in 2d 1h"),
                ):
                    launcher_cli.run_cli(args_q)
                data_after_q = launcher_storage.load_data()
                self.assertEqual(data_after_q["profiles"][0]["quota_5h"], "80%")
                self.assertEqual(data_after_q["profiles"][0]["quota_5h_reset"], "Reset in 02:00")

                # 2. --toggle safely handles None id/name
                args_t = SimpleNamespace(**{**base_args, "toggle": "u1@test.com"})
                launcher_cli.run_cli(args_t)
                self.assertFalse(launcher_storage.load_data()["profiles"][0]["enabled"])

                # 3. --delete removes last profile AND account without rebuild
                args_d = SimpleNamespace(**{**base_args, "delete": "u1@test.com"})
                launcher_cli.run_cli(args_d)
                self.assertEqual(launcher_storage.load_accounts(), [])
                self.assertEqual(launcher_storage.load_data()["profiles"], [])

    def test_proxy_control_csrf_and_googleapis_anchoring(self):
        from launcher_paths import PROXY_PAC

        code = """
        const { isAllowedControlRequest, handleOAuthRoute } = require("./proxy/oauth_handler");
        const http = require("node:http");

        function makeReq(url, headers = {}) {
          return { url, method: "GET", headers };
        }
        const noHdr = isAllowedControlRequest(makeReq("/_proxy_action?cmd=pause", {}), 20130);
        const badOrigin = isAllowedControlRequest(makeReq("/_proxy_action?cmd=pause", {
          "x-antigravity-control": "1",
          "origin": "https://evil.example"
        }), 20130);
        const badFetchSite = isAllowedControlRequest(makeReq("/_proxy_action?cmd=pause", {
          "x-antigravity-control": "1",
          "sec-fetch-site": "cross-site"
        }), 20130);
        const goodReq = isAllowedControlRequest(makeReq("/_proxy_action?cmd=pause", {
          "x-antigravity-control": "1"
        }), 20130);

        let statusOut = 0;
        let bodyOut = "";
        const fakeRes = {
          writeHead: (s) => { statusOut = s; },
          end: (b) => { bodyOut = b; }
        };
        handleOAuthRoute(makeReq("/_oauth/start", {}), fakeRes, { proxyPort: 20130 }).then(() => {
          const targetRegex = /^[a-z0-9.-]*(?:cloudcode|cloudaicompanion|generativelanguage)[a-z0-9.-]*\\.googleapis\\.com$/i;
          console.log(JSON.stringify({
            noHdr, badOrigin, badFetchSite, goodReq,
            oauthStartStatus: statusOut,
            matchDaily: targetRegex.test("daily-cloudcode-pa.googleapis.com"),
            matchSandbox: targetRegex.test("preprod-daily-cloudcode-pa.sandbox.googleapis.com"),
            rejectEvilCompanion: targetRegex.test("companion.evil.com"),
            rejectEvilCloudcode: targetRegex.test("evil-cloudcode.com"),
            rejectOtherGoogleApi: targetRegex.test("storage.googleapis.com")
          }));
        });
        """
        out = run_node(code)
        self.assertFalse(out["noHdr"])
        self.assertFalse(out["badOrigin"])
        self.assertFalse(out["badFetchSite"])
        self.assertTrue(out["goodReq"])
        self.assertEqual(out["oauthStartStatus"], 403)
        self.assertTrue(out["matchDaily"])
        self.assertTrue(out["matchSandbox"])
        self.assertFalse(out["rejectEvilCompanion"])
        self.assertFalse(out["rejectEvilCloudcode"])
        self.assertFalse(out["rejectOtherGoogleApi"])

        # Verify PAC also rejects non-googleapis domains
        pac_code = f"""
        const b64 = {json.dumps(PROXY_PAC)}.split(",")[1];
        const fn = new Function(Buffer.from(b64, "base64").toString("utf8") + "; return FindProxyForURL;")();
        console.log(JSON.stringify({{
          google: fn("https://daily-cloudcode-pa.googleapis.com/v1", "daily-cloudcode-pa.googleapis.com"),
          nonGoogle: fn("https://github.com/org/cloudcode", "github.com"),
          evilCompanion: fn("https://companion.evil.com/", "companion.evil.com")
        }}));
        """
        pac_out = run_node(pac_code)
        self.assertIn("PROXY 127.0.0.1:20130", pac_out["google"])
        self.assertEqual(pac_out["nonGoogle"], "DIRECT")
        self.assertEqual(pac_out["evilCompanion"], "DIRECT")

    def test_compressed_upstream_response_failover_attribution_and_timeout_single_log(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            code = f"""
            const zlib = require("node:zlib");
            const https = require("node:https");
            const {{ EventEmitter }} = require("node:events");
            const {{ getDb, closeDb }} = require("./proxy/db");
            const {{ executeGoogleChatRequest }} = require("./proxy/chat_handler");

            const db = getDb({json.dumps(db_path)}, {json.dumps(tmp_dir)});
            const logId = db.insertLog({{
              kind: "request", tag: "MAIN", reqNum: 10, action: "gemini-4-neon-high",
              model: "gemini-4-neon-high", accountEmail: "acc1@test.com", details: "attempt 1"
            }});

            const sseChunk = 'data: {{"usageMetadata":{{"promptTokenCount":120,"candidatesTokenCount":30,"cachedContentTokenCount":10,"totalTokenCount":150}}}}\\n\\n';
            const gzResp = zlib.gzipSync(Buffer.from(sseChunk, "utf8"));

            let callNum = 0;
            https.request = (_opts, cb) => {{
              callNum++;
              const req = new EventEmitter();
              req.destroyed = false;
              req.write = () => {{}};
              req.end = () => {{
                const gRes = new EventEmitter();
                if (callNum === 1) {{
                  gRes.statusCode = 429;
                  gRes.headers = {{ "content-type": "application/json" }};
                  cb(gRes);
                  gRes.emit("data", Buffer.from('{{"error":"rate_limited"}}'));
                  gRes.emit("end");
                }} else {{
                  gRes.statusCode = 200;
                  gRes.headers = {{ "content-type": "text/event-stream", "content-encoding": "gzip" }};
                  gRes.complete = true;
                  gRes.pipe = (dest) => {{ dest.end(gzResp); }};
                  cb(gRes);
                  gRes.emit("data", gzResp);
                  gRes.emit("end");
                }}
              }};
              return req;
            }};

            const clientRes = new EventEmitter();
            clientRes.headersSent = false;
            clientRes.writableEnded = false;
            clientRes.destroyed = false;
            clientRes.closed = false;
            clientRes.writeHead = () => {{ clientRes.headersSent = true; }};
            const done = new Promise((resolve) => {{
              clientRes.end = () => {{ clientRes.writableEnded = true; resolve(); }};
            }});

            const acc1 = {{ id: "1", email: "acc1@test.com", accessToken: "t1" }};
            const acc2 = {{ id: "2", email: "acc2@test.com", accessToken: "t2" }};
            const ctx = {{
              config: {{ DB_FILE: {json.dumps(db_path)}, CONFIG_DIR: {json.dumps(tmp_dir)} }},
              logId,
              accounts: [acc1, acc2],
              maxFailoverAttempts: 2,
              isAccountLocked: false,
              requestsPerAccount: 1,
              requestCount: 1,
              nextAccount: () => acc2,
              writeLiveStatus: () => {{}}
            }};

            executeGoogleChatRequest(acc1, Buffer.from('{{}}'), "/v1internal:generateContent", "POST", {{}}, clientRes, ctx);
            done.then(() => {{
              setTimeout(() => {{
                const revBefore = db.getMeta("config_rev", "0");
                db.updateAccountToken({{ id: "1", email: "acc1@test.com", accessToken: "t1_new", refreshToken: "r1", expiresAt: Date.now() + 3600000 }});
                const revAfter = db.getMeta("config_rev", "0");
                closeDb({json.dumps(db_path)});
                console.log(JSON.stringify({{ revBefore, revAfter }}));
              }}, 20);
            }});
            """
            out = run_node(code)
            self.assertEqual(out["revBefore"], out["revAfter"])

            conn = sqlite3.connect(db_path)
            row = conn.execute(
                "SELECT account_email, tokens_sent, tokens_recv, tokens_cached FROM logs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            conn.close()
            self.assertEqual(row, ("acc2@test.com", 120, 30, 10))

            # Verify timeout logs dynamic Timeout (Xs) without a duplicate Upstream Error row
            timeout_code = f"""
            const https = require("node:https");
            const {{ EventEmitter }} = require("node:events");
            const {{ closeDb }} = require("./proxy/db");
            const {{ executeGoogleChatRequest }} = require("./proxy/chat_handler");

            const origSetTimeout = global.setTimeout;
            global.setTimeout = (fn, _ms, ...args) => origSetTimeout(fn, 10, ...args);
            https.request = (_opts, _cb) => {{
              const req = new EventEmitter();
              req.destroyed = false;
              req.write = () => {{}};
              req.end = () => {{}};
              req.destroy = (err) => {{
                req.destroyed = true;
                setImmediate(() => req.emit("error", err));
              }};
              return req;
            }};

            const clientRes = new EventEmitter();
            clientRes.headersSent = false;
            clientRes.writableEnded = false;
            clientRes.destroyed = false;
            clientRes.closed = false;
            clientRes.writeHead = () => {{ clientRes.headersSent = true; }};
            clientRes.end = () => {{ clientRes.writableEnded = true; }};

            const acc = {{ id: "1", email: "acc1@test.com", accessToken: "t1" }};
            const ctx = {{
              config: {{ DB_FILE: {json.dumps(db_path)}, CONFIG_DIR: {json.dumps(tmp_dir)} }},
              accounts: [acc],
              isAccountLocked: true,
              nextAccount: () => null,
              writeLiveStatus: () => {{}}
            }};
            executeGoogleChatRequest(acc, Buffer.from('{{}}'), "/v1internal:generateContent", "POST", {{}}, clientRes, ctx)
              .then(() => {{
                setTimeout(() => {{
                  closeDb({json.dumps(db_path)});
                  console.log(JSON.stringify({{ ok: true }}));
                }}, 30);
              }});
            """
            run_node(timeout_code)
            conn2 = sqlite3.connect(db_path)
            timeout_rows = conn2.execute(
                "SELECT kind, action FROM logs WHERE kind IN ('timeout', 'upstream_error') ORDER BY id ASC"
            ).fetchall()
            conn2.close()
            self.assertEqual(timeout_rows, [("timeout", "Timeout (45s)")])

    def test_backup_merge_includes_model_rules_and_cert_hex_serial(self):
        import launcher_backup
        import launcher_paths
        import launcher_storage

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            zip_path = os.path.join(tmp_dir, "bak.zip")
            with patch.object(launcher_paths, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_paths, "DB_FILE", db_path), \
                 patch.object(launcher_storage, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_storage, "DB_FILE", db_path):
                launcher_storage.save_accounts([{"id": "a1", "email": "u1@test.com", "accessToken": "t1"}])
                launcher_storage.save_data({
                    "settings": {"model_rules": [{"id": "r1", "name": "VIP", "patterns": ["opus"], "accounts": [{"email": "u1@test.com"}]}]},
                    "profiles": [{"id": "a1", "email": "u1@test.com", "enabled": True, "order": 1}],
                })
                ok, _ = launcher_backup.create_backup(zip_path)
                self.assertTrue(ok)

                # Local DB has another rule; merge should combine without duplicating r1
                launcher_storage.save_data({
                    "settings": {"model_rules": [{"id": "r2", "name": "Free", "patterns": ["flash"], "accounts": [{"email": "u1@test.com"}]}]},
                    "profiles": [{"id": "a1", "email": "u1@test.com", "enabled": True, "order": 1}],
                })
                ok_r, _ = launcher_backup.restore_backup(zip_path, mode="merge")
                self.assertTrue(ok_r)
                rules = launcher_storage.load_data()["settings"]["model_rules"]
                self.assertEqual([r["id"] for r in rules], ["r2", "r1"])

                # Merging again does not duplicate r1
                ok_r2, _ = launcher_backup.restore_backup(zip_path, mode="merge")
                self.assertTrue(ok_r2)
                rules2 = launcher_storage.load_data()["settings"]["model_rules"]
                self.assertEqual(len(rules2), 2)

            cert_dir = os.path.join(tmp_dir, "certs")
            cert_out = run_node(f"""
            const fs = require("node:fs");
            const forge = require("./proxy/node_modules/node-forge");
            const {{ createLeafCertificate }} = require("./proxy/cert_provider");
            const res = createLeafCertificate({json.dumps(cert_dir)});
            const leafPem = res.cert.split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----";
            const cert = forge.pki.certificateFromPem(leafPem);
            console.log(JSON.stringify({{ serial: cert.serialNumber }}));
            """)
            self.assertRegex(cert_out["serial"], r"^[0-9a-fA-F]{32}$")

    def test_streaming_large_gzip_response_and_socket_eviction_and_error_correlation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            code = f"""
            const zlib = require("node:zlib");
            const https = require("node:https");
            const {{ EventEmitter }} = require("node:events");
            const {{ getDb, closeDb }} = require("./proxy/db");
            const {{ agentPool }} = require("./proxy/agent_pool");
            const {{ executeGoogleChatRequest }} = require("./proxy/chat_handler");

            const db = getDb({json.dumps(db_path)}, {json.dumps(tmp_dir)});
            const logId = db.insertLog({{
              kind: "request", tag: "MAIN", reqNum: 77, action: "gemini-4-hydrogen-high",
              model: "gemini-4-hydrogen-high", accountEmail: "acc1@test.com", details: "large stream"
            }});

            const filler = 'data: {{"candidates":[{{"content":{{"parts":[{{"text":"' + "x".repeat(40000) + '"}}]}}}}]}}\\n\\n';
            const bigParts = Array(120).fill(filler);
            bigParts.push('data: {{"usageMetadata":{{"promptTokenCount":500,"candidatesTokenCount":80,"cachedContentTokenCount":20,"totalTokenCount":580}}}}\\n\\n');
            const bigGz = zlib.gzipSync(Buffer.from(bigParts.join(""), "utf8"));
            const uncompressedBytes = bigParts.join("").length;

            const acc = {{ id: "1", email: "acc1@test.com", accessToken: "t1" }};
            const agent = agentPool.getAgentForAccount(acc);
            let idleDestroyed = false;
            let activeDestroyed = false;
            const fakeIdle = {{ destroyed: false, destroy() {{ idleDestroyed = true; this.destroyed = true; }} }};
            const fakeActive = {{ destroyed: false, destroy() {{ activeDestroyed = true; this.destroyed = true; }} }};
            agent.freeSockets["h:443"] = [fakeIdle];
            agent.sockets["h:443"] = [fakeActive];

            // Scenario 1: Pre-header ECONNRESET retries cleanly without logging Upstream Error and preserves active sockets
            let step = 0;
            https.request = (_opts, cb) => {{
              step++;
              const req = new EventEmitter();
              req.destroyed = false;
              req.destroy = () => {{ req.destroyed = true; }};
              req.write = () => {{}};
              req.end = () => {{
                if (step === 1) {{
                  const err = new Error("read ECONNRESET");
                  err.code = "ECONNRESET";
                  setImmediate(() => req.emit("error", err));
                }} else {{
                  const gRes = new EventEmitter();
                  gRes.statusCode = 200;
                  gRes.headers = {{ "content-type": "text/event-stream", "content-encoding": "gzip" }};
                  gRes.complete = true;
                  gRes.pipe = (dest) => {{ dest.end(bigGz); }};
                  cb(gRes);
                  const mid = Math.floor(bigGz.length / 2);
                  gRes.emit("data", bigGz.subarray(0, mid));
                  gRes.emit("data", bigGz.subarray(mid));
                  gRes.emit("end");
                }}
              }};
              return req;
            }};

            function makeClientRes() {{
              const cr = new EventEmitter();
              cr.headersSent = false;
              cr.writableEnded = false;
              cr.destroyed = false;
              cr.closed = false;
              cr.writeHead = () => {{ cr.headersSent = true; }};
              cr.destroy = () => {{ cr.destroyed = true; }};
              return cr;
            }}

            const ctx = {{
              config: {{ DB_FILE: {json.dumps(db_path)}, CONFIG_DIR: {json.dumps(tmp_dir)} }},
              logId,
              reqNum: 77,
              modelName: "gemini-4-hydrogen-high",
              accounts: [acc],
              isAccountLocked: true,
              nextAccount: () => null,
              writeLiveStatus: () => {{}}
            }};

            const cr1 = makeClientRes();
            const done1 = new Promise((resolve) => {{
              cr1.end = () => {{ cr1.writableEnded = true; resolve(); }};
            }});
            executeGoogleChatRequest(acc, Buffer.from('{{}}'), "/v1internal:streamGenerateContent", "POST", {{}}, cr1, ctx);
            done1.then(() => {{
              setTimeout(() => {{
                const preHeaderIdleDestroyed = idleDestroyed;
                const preHeaderActiveDestroyed = activeDestroyed;

                // Scenario 2: Mid-stream post-header ECONNRESET logs upstream_error with req_num & model
                https.request = (_opts, _cb) => {{
                  const req = new EventEmitter();
                  req.destroyed = false;
                  req.write = () => {{}};
                  req.end = () => {{
                    const err = new Error("read ECONNRESET");
                    err.code = "ECONNRESET";
                    setImmediate(() => req.emit("error", err));
                  }};
                  return req;
                }};
                const cr2 = makeClientRes();
                cr2.headersSent = true;
                cr2.end = () => {{}};
                executeGoogleChatRequest(acc, Buffer.from('{{}}'), "/v1internal:streamGenerateContent", "POST", {{}}, cr2, ctx)
                  .then(() => {{
                    setTimeout(() => {{
                      closeDb({json.dumps(db_path)});
                      console.log(JSON.stringify({{
                        uncompressedBytes,
                        preHeaderIdleDestroyed,
                        preHeaderActiveDestroyed
                      }}));
                    }}, 30);
                  }});
              }}, 50);
            }});
            """
            out = run_node(code)
            self.assertGreater(out["uncompressedBytes"], 4 * 1024 * 1024)
            self.assertTrue(out["preHeaderIdleDestroyed"])
            self.assertFalse(out["preHeaderActiveDestroyed"])

            conn = sqlite3.connect(db_path)
            tok_row = conn.execute(
                "SELECT tokens_sent, tokens_recv, tokens_cached FROM logs WHERE id = 1"
            ).fetchone()
            err_rows = conn.execute(
                "SELECT kind, req_num, model, details FROM logs WHERE kind = 'upstream_error'"
            ).fetchall()
            conn.close()
            self.assertEqual(tok_row, (500, 80, 20))
            self.assertEqual(len(err_rows), 1)
            self.assertEqual(err_rows[0][0], "upstream_error")
            self.assertEqual(err_rows[0][1], 77)
            self.assertEqual(err_rows[0][2], "gemini-4-hydrogen-high")
            self.assertIn("ECONNRESET", err_rows[0][3])

    def test_proactive_refresh_skips_cooldown_and_oauth_manual_consumes_session(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            code = f"""
            const {{ EventEmitter }} = require("node:events");
            const {{ checkProactiveTokenRefresh }} = require("./proxy/token_manager");
            const {{ handleOAuthRoute }} = require("./proxy/oauth_handler");
            const {{ closeDb }} = require("./proxy/db");

            let fetchCalls = 0;
            global.fetch = async (url) => {{
              fetchCalls++;
              if (String(url).includes("oauth2.googleapis.com/token")) {{
                return {{ ok: true, json: async () => ({{ access_token: "at_new", refresh_token: "rt_new", expires_in: 3600 }}) }};
              }}
              if (String(url).includes("userinfo")) {{
                return {{ ok: true, json: async () => ({{ email: "oauth@test.com", name: "OAuth User" }}) }};
              }}
              return {{ ok: true, json: async () => ({{ cloudaicompanionProject: "proj-1" }}) }};
            }};

            async function run() {{
              await checkProactiveTokenRefresh([
                {{ id: "c1", email: "cool@test.com", accessToken: "", refreshToken: "rt", unhealthyUntil: Date.now() + 60000 }}
              ], {{}});
              const fetchAfterCooldown = fetchCalls;

              let startBody = "";
              await handleOAuthRoute(
                {{ url: "/_oauth/start?lang=en", method: "GET", headers: {{ "x-antigravity-control": "1" }} }},
                {{ writeHead: () => {{}}, end: (b) => {{ startBody = b; }} }},
                {{ config: {{ DB_FILE: {json.dumps(db_path)}, CONFIG_DIR: {json.dumps(tmp_dir)}, GOOGLE_CLIENT_ID: "cid", GOOGLE_CLIENT_SECRET: "sec", ACCOUNTS_FILE: "" }}, proxyPort: 20130, profilesFile: "", profilesBaseDir: {json.dumps(tmp_dir)}, loadState: () => {{}} }}
              );
              const {{ state }} = JSON.parse(startBody);

              function callManual(payloadObj) {{
                return new Promise((resolve) => {{
                  const req = new EventEmitter();
                  req.url = "/_oauth/manual";
                  req.method = "POST";
                  req.headers = {{ "x-antigravity-control": "1" }};
                  let status = 0;
                  const res = {{
                    writeHead: (s) => {{ status = s; }},
                    end: (b) => resolve({{ status, body: b }})
                  }};
                  handleOAuthRoute(req, res, {{
                    config: {{ DB_FILE: {json.dumps(db_path)}, CONFIG_DIR: {json.dumps(tmp_dir)}, GOOGLE_CLIENT_ID: "cid", GOOGLE_CLIENT_SECRET: "sec", ACCOUNTS_FILE: "" }},
                    proxyPort: 20130, profilesFile: "", profilesBaseDir: {json.dumps(tmp_dir)}, loadState: () => {{}}
                  }});
                  req.emit("data", JSON.stringify(payloadObj));
                  req.emit("end");
                }});
              }}

              const r1 = await callManual({{ code: "abc", state }});
              const r2 = await callManual({{ code: "abc", state }});
              closeDb({json.dumps(db_path)});
              console.log(JSON.stringify({{ fetchAfterCooldown, s1: r1.status, s2: r2.status }}));
            }}
            run();
            """
            out = run_node(code)
            self.assertEqual(out["fetchAfterCooldown"], 0)
            self.assertEqual(out["s1"], 200)
            self.assertEqual(out["s2"], 400)

    def test_delete_account_completely_preserves_other_blank_email_profiles(self):
        import launcher_paths
        import launcher_storage

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            with patch.object(launcher_paths, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_paths, "DB_FILE", db_path), \
                 patch.object(launcher_storage, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_storage, "DB_FILE", db_path):
                launcher_storage.save_accounts([
                    {"id": "p1", "email": "", "name": "First", "accessToken": "t1"},
                    {"id": "p2", "email": "", "name": "Second", "accessToken": "t2"},
                ])
                launcher_storage.save_data({
                    "settings": {"requests_per_account": 1},
                    "profiles": [
                        {"id": "p1", "email": "", "name": "First", "enabled": True, "order": 1},
                        {"id": "p2", "email": "", "name": "Second", "enabled": True, "order": 2},
                    ],
                })
                res_data = launcher_storage.delete_account_completely({"id": "p1", "email": ""})
                self.assertEqual([p["id"] for p in res_data["profiles"]], ["p2"])
                self.assertEqual([a["id"] for a in launcher_storage.load_accounts()], ["p2"])

    def test_launch_profile_refuses_tls_bypass_and_handles_missing_node(self):
        import launcher_paths
        import launcher_storage
        import launcher_proxy

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            fake_bin = os.path.join(tmp_dir, "antigravity.exe")
            fake_script = os.path.join(tmp_dir, "index.js")
            with open(fake_bin, "wb") as f:
                f.write(b"stub")
            with open(fake_script, "w", encoding="utf-8") as f:
                f.write("// stub")

            with patch.object(launcher_paths, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_paths, "DB_FILE", db_path), \
                 patch.object(launcher_storage, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_storage, "DB_FILE", db_path), \
                 patch.object(launcher_proxy, "PROXY_SCRIPT", fake_script):
                with patch.object(launcher_proxy, "is_proxy_running", return_value=False), \
                     patch.object(launcher_proxy.subprocess, "Popen", side_effect=FileNotFoundError("node")):
                    self.assertFalse(launcher_proxy.ensure_proxy_running())

                launcher_storage.save_data({
                    "settings": {"app_binary": fake_bin},
                    "profiles": [{"id": "p1", "email": "u1@test.com", "enabled": True, "order": 1}],
                })
                with patch.object(launcher_proxy, "ensure_proxy_running", return_value=True), \
                     patch.object(launcher_proxy, "ensure_combined_ca_bundle", return_value=os.path.join(tmp_dir, "missing.crt")), \
                     patch.object(launcher_proxy, "get_certificate_spki_fingerprint", return_value=""), \
                     patch.object(launcher_proxy, "is_root_ca_installed", return_value=False), \
                     patch.object(launcher_proxy.subprocess, "Popen") as mock_popen:
                    ok = launcher_proxy.launch_profile(os.path.join(tmp_dir, "prof1"), target="app", use_proxy=True)
                    self.assertFalse(ok)
                    mock_popen.assert_not_called()

    def test_monitor_escapes_html_in_status_fields(self):
        from PyQt6.QtWidgets import QApplication, QLabel, QPushButton
        import launcher_monitor

        _app = QApplication.instance() or QApplication(["-platform", "offscreen"])
        with tempfile.TemporaryDirectory() as tmp_dir:
            status_path = os.path.join(tmp_dir, "live_status.json")
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump({
                    "status": "sending",
                    "account_name": "<img src=x onerror=alert(1)>",
                    "method": "POST",
                    "endpoint": "/v1/<script>alert(1)</script>[SUBAGENT]",
                    "current_req": 1,
                    "requests_per_account": 2,
                    "total_requests": 5,
                }, f)
            win = SimpleNamespace(
                mon_dot=QLabel(),
                mon_ep=QLabel(),
                mon_acc=QLabel(),
                mon_req=QLabel(),
                mon_total=QLabel(),
                btn_proxy_toggle=QPushButton(),
                btn_proxy_next=QPushButton(),
            )
            with patch.object(launcher_monitor, "STATUS_FILE", status_path), \
                 patch.object(launcher_monitor, "is_proxy_running", return_value=True):
                launcher_monitor.update_monitor_ui(win)
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", win.mon_acc.text())
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", win.mon_ep.text())

    def test_real_qobject_cooldown_and_oauth_copy_timer_avoid_3arg_singleshot(self):
        from PyQt6.QtWidgets import QApplication, QPushButton, QLabel, QWidget, QDialog
        from PyQt6.QtCore import QTimer
        import launcher_quota_runner
        import launcher_oauth

        _app = QApplication.instance() or QApplication(["-platform", "offscreen"])

        class RealQuotaWin(QWidget):
            def __init__(self):
                super().__init__()
                self.data = {"profiles": []}
                self.cooldown_remaining = 0
                self.is_refreshing_quota = True
                self.refreshing_profile_ids = set()
                self.btn_refresh_all = QPushButton()
                self.lbl_info = QLabel()
                self.updated = []

            def _update_row_quota(self, *args):
                self.updated.append(args)

        win = RealQuotaWin()
        with patch.object(launcher_quota_runner, "save_data"):
            launcher_quota_runner.handle_all_done(win, [], 12345)

        self.assertFalse(win.is_refreshing_quota)
        self.assertIsNotNone(getattr(win, "cooldown_timer", None))
        self.assertIs(win.cooldown_timer.parent(), win)
        self.assertTrue(win.cooldown_timer.isSingleShot())
        self.assertTrue(win.cooldown_timer.isActive())

        launcher_quota_runner.cooldown_tick(win)
        self.assertGreater(win.cooldown_remaining, 0)
        win.cooldown_timer.stop()
        win.deleteLater()

        btn = QPushButton("Copy")
        t = QTimer(btn)
        t.setSingleShot(True)
        self.assertIs(t.parent(), btn)

        captured_dialogs = []
        test_case = self

        class InspectDialog(QDialog):
            def exec(self):
                captured_dialogs.append(self)
                btn_copy = next(b for b in self.findChildren(QPushButton) if b.text())
                btn_copy.click()
                timers = [c for c in btn_copy.findChildren(QTimer) if c.isSingleShot()]
                test_case.assertEqual(len(timers), 1)
                test_case.assertTrue(timers[0].isActive())
                timers[0].stop()
                return QDialog.DialogCode.Rejected

        with tempfile.TemporaryDirectory() as tmp_dir, \
             patch.object(launcher_oauth, "ensure_proxy_running", return_value=True), \
             patch.object(launcher_oauth.urllib.request, "urlopen") as mock_open, \
             patch.object(launcher_oauth.webbrowser, "open"), \
             patch.object(launcher_oauth, "QDialog", InspectDialog), \
             patch.object(launcher_oauth, "resolve_storage_context", return_value=(tmp_dir, os.path.join(tmp_dir, "a.db"), {})), \
             patch.object(launcher_oauth.launcher_db, "get_meta", return_value="0"), \
             patch.object(launcher_oauth, "load_accounts", return_value=[]):
            mock_open.return_value.__enter__.return_value.read.return_value = b'{"authUrl":"https://accounts.google.com/o/oauth2/v2/auth"}'
            launcher_oauth.start_google_oauth_flow(win)
        self.assertEqual(len(captured_dialogs), 1)

    def test_launch_profile_aborts_when_proxy_fails_to_start(self):
        import launcher_paths
        import launcher_storage
        import launcher_proxy

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            fake_bin = os.path.join(tmp_dir, "antigravity.exe")
            with open(fake_bin, "wb") as f:
                f.write(b"stub")

            with patch.object(launcher_paths, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_paths, "DB_FILE", db_path), \
                 patch.object(launcher_storage, "CONFIG_DIR", tmp_dir), \
                 patch.object(launcher_storage, "DB_FILE", db_path):
                launcher_storage.save_data({
                    "settings": {"app_binary": fake_bin},
                    "profiles": [{"id": "p1", "email": "u1@test.com", "enabled": True, "order": 1}],
                })
                with patch.object(launcher_proxy, "ensure_proxy_running", return_value=False), \
                     patch.object(launcher_proxy.subprocess, "Popen") as mock_popen:
                    ok = launcher_proxy.launch_profile(os.path.join(tmp_dir, "prof1"), target="app", use_proxy=True)
                self.assertFalse(ok)
                mock_popen.assert_not_called()

    def test_stop_proxy_prefers_graceful_shutdown_over_taskkill(self):
        import http.server
        import threading
        import launcher_proxy

        received = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("X-Antigravity-Control")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"success":true}')
                threading.Thread(target=self.server.shutdown, daemon=True).start()

            def log_message(self, fmt, *args):
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        with tempfile.TemporaryDirectory() as tmp_dir:
            pid_file = os.path.join(tmp_dir, "proxy.pid")
            with open(pid_file, "w", encoding="utf-8") as f:
                f.write("999999")
            try:
                with patch.object(launcher_proxy, "PROXY_PORT", port), \
                     patch.object(launcher_proxy, "CONFIG_DIR", tmp_dir), \
                     patch.object(launcher_proxy, "PID_FILE", pid_file), \
                     patch.object(launcher_proxy.subprocess, "run") as mock_run:
                    launcher_proxy.stop_proxy()
            finally:
                try:
                    srv.server_close()
                except Exception:
                    pass
                th.join(timeout=2)

            self.assertEqual(received, [("/_proxy_action?cmd=shutdown", "1")])
            self.assertFalse(os.path.exists(pid_file))
            mock_run.assert_not_called()

    def test_connect_target_guard_and_oauth_manual_body_cap(self):
        res = run_node(r"""
            const assert = require("node:assert/strict");
            const { EventEmitter } = require("node:events");
            const { isAllowedConnectTarget } = require("./proxy/socket_cleanup");
            const { handleOAuthRoute } = require("./proxy/oauth_handler");

            assert.equal(isAllowedConnectTarget("daily-cloudcode-pa.googleapis.com", 443), true);
            assert.equal(isAllowedConnectTarget("daily-cloudcode-pa.googleapis.com", 80), false);
            assert.equal(isAllowedConnectTarget("127.0.0.1", 443), false);
            assert.equal(isAllowedConnectTarget("localhost", 443), false);
            assert.equal(isAllowedConnectTarget("192.168.1.10", 443), false);
            assert.equal(isAllowedConnectTarget("172.16.0.5", 443), false);
            assert.equal(isAllowedConnectTarget("::1", 443), false);

            (async () => {
              const req = new EventEmitter();
              req.url = "/_oauth/manual";
              req.method = "POST";
              req.headers = { host: "127.0.0.1:20130", "x-antigravity-control": "1" };
              req.destroy = () => { req.destroyed = true; };
              let statusCode = 0;
              let bodyText = "";
              const res = {
                headersSent: false, destroyed: false, closed: false, writableEnded: false,
                writeHead(code) { statusCode = code; this.headersSent = true; },
                end(txt) { bodyText = String(txt || ""); this.writableEnded = true; }
              };
              const handled = await handleOAuthRoute(req, res, { config: {}, proxyPort: 20130 });
              assert.equal(handled, true);
              req.emit("data", Buffer.alloc(70000, 97));
              assert.equal(statusCode, 413);
              assert.equal(req.destroyed, true);
              req.emit("end");
              console.log(JSON.stringify({ ok: true, statusCode, bodyText }));
            })();
        """)
        self.assertTrue(res["ok"])
        self.assertEqual(res["statusCode"], 413)

    def test_launcher_db_schema_cache_survives_db_recreation(self):
        import launcher_db

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            launcher_db.save_app_data(
                {"settings": {"theme": "light"}, "profiles": []},
                allow_empty_profiles=True,
                db_path=db_path,
                config_dir=tmp_dir,
            )
            self.assertIn(os.path.abspath(db_path), launcher_db._INITIALIZED_DBS)
            for suffix in ("", "-wal", "-shm"):
                p = db_path + suffix
                if os.path.exists(p):
                    os.remove(p)

            data = launcher_db.load_app_data(db_path=db_path, config_dir=tmp_dir)
            self.assertEqual(data["settings"], {})
            self.assertEqual(data["profiles"], [])

    def test_connect_host_and_dns_lookup_hardening(self):
        res = run_node(r"""
            const assert = require("node:assert/strict");
            const { isAllowedConnectTarget, createSafeConnectLookup } = require("./proxy/socket_cleanup");

            assert.equal(isAllowedConnectTarget("::ffff:127.0.0.1", 443), false);
            assert.equal(isAllowedConnectTarget("[::ffff:7f00:1]", 443), false);
            assert.equal(isAllowedConnectTarget("[::ffff:169.254.169.254]", 443), false);
            assert.equal(isAllowedConnectTarget("fe80::1%eth0", 443), false);
            assert.equal(isAllowedConnectTarget("::", 443), false);
            assert.equal(isAllowedConnectTarget("0:0:0:0:0:0:0:0", 443), false);
            assert.equal(isAllowedConnectTarget("localhost.", 443), false);
            assert.equal(isAllowedConnectTarget("0.0.0.0", 443), false);
            assert.equal(isAllowedConnectTarget("100.64.0.1", 443), false);
            assert.equal(isAllowedConnectTarget("8.8.8.8", 443), true);

            const singleLoopback = createSafeConnectLookup((_h, _o, cb) => cb(null, "127.0.0.1", 4));
            let singleErr = null;
            singleLoopback("evil.example", {}, (err) => { singleErr = err; });
            assert.equal(singleErr && singleErr.code, "EACCES");

            const allPrivate = createSafeConnectLookup((_h, _o, cb) => cb(null, [{ address: "10.0.0.1", family: 4 }]));
            let allErr = null;
            allPrivate("evil.example", { all: true }, (err) => { allErr = err; });
            assert.equal(allErr && allErr.code, "EACCES");

            const publicLookup = createSafeConnectLookup((_h, _o, cb) => cb(null, "142.250.190.78", 4));
            let okAddr = "";
            publicLookup("google.com", {}, (err, addr) => {
              assert.equal(err, null);
              okAddr = addr;
            });
            assert.equal(okAddr, "142.250.190.78");
            console.log(JSON.stringify({ ok: true }));
        """)
        self.assertTrue(res["ok"])

    def test_loopback_proxy_control_bypasses_http_proxy_env(self):
        import http.server
        import threading
        import launcher_proxy
        import launcher_monitor

        received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("X-Antigravity-Control")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()

        with tempfile.TemporaryDirectory() as tmp_dir:
            cmd_file = os.path.join(tmp_dir, "proxy_cmd.json")
            try:
                with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1"}), \
                     patch.object(launcher_monitor, "PROXY_PORT", port), \
                     patch.object(launcher_monitor, "CMD_FILE", cmd_file):
                    ok = launcher_proxy.send_proxy_control_action("cmd=ping", port=port, timeout=0.5)
                    self.assertTrue(ok)
                    launcher_monitor.send_proxy_cmd(None, "pin_account", {"account": "test"})
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)

            self.assertEqual(
                received,
                [
                    ("/_proxy_action?cmd=ping", "1"),
                    ("/_proxy_action?cmd=pin_account&account=test", "1"),
                ],
            )
            self.assertFalse(os.path.exists(cmd_file))

    def test_launcher_db_schema_cache_invalidates_on_atomic_swap(self):
        import launcher_db

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "antigravity.db")
            swap_path = os.path.join(tmp_dir, "swap.db")
            launcher_db.save_app_data(
                {"settings": {"theme": "dark"}, "profiles": []},
                allow_empty_profiles=True,
                db_path=db_path,
                config_dir=tmp_dir,
            )
            old_id = launcher_db._INITIALIZED_DBS[os.path.abspath(db_path)]

            raw_conn = sqlite3.connect(swap_path)
            raw_conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            raw_conn.commit()
            raw_conn.close()
            os.replace(swap_path, db_path)

            data = launcher_db.load_app_data(db_path=db_path, config_dir=tmp_dir)
            self.assertEqual(data["settings"], {})
            self.assertEqual(data["profiles"], [])
            self.assertNotEqual(launcher_db._INITIALIZED_DBS[os.path.abspath(db_path)], old_id)


if __name__ == "__main__":
    unittest.main()
