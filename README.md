# Antigravity Hub

v0.2.4 | [MIT License](https://opensource.org/licenses/MIT)

Multi-account manager and local transparent micro-proxy (`127.0.0.1:20130`) for **Antigravity 2.0 (Desktop)** and **Antigravity IDE**. Supports Google account rotation, inline pinning, multi-model routing rules, real-time quota tracking, and subagent session isolation.

---

## Quick Installation

**Prerequisites**: `Python 3.8+` and `Node.js 22.5+` (required for built-in `node:sqlite`).

### Windows
```cmd
git clone https://github.com/JunMystery/antigravity-hub.git
cd antigravity-hub
setup.bat
launch.bat
```

### Linux
```bash
git clone https://github.com/JunMystery/antigravity-hub.git
cd antigravity-hub
chmod +x setup.sh launch.sh
./setup.sh
./launch.sh
```

Setup scripts automatically stop any background Micro-Proxy before updating dependencies and certificates so existing SQLite data remains intact.

---

## Key Features

- **Direct Pass-Through Proxy**: Forwards native Google Cloud Code requests directly on port `20130` with per-account socket pools, non-disruptive idle socket eviction on stream errors/aborts, transparent compression/Connect-framing handling (`gzip`, `deflate`, `br`, `zstd`) for Model Rules and streaming token accounting, and resilient handling for long-thinking SSE streams.
- **Round-Robin & Inline Account Pinning**: Rotates active Google accounts by request threshold with automatic failover on quota or auth errors, highlights the live proxied account on the compact Dashboard status bar, provides an inline Auto/Account selector, and persists window size, position, and maximized state across tray minimize/restore and restarts.
- **Full Theme Support**: System / Dark (Catppuccin Mocha) / Light (Catppuccin Latte) themes across all views, dialogs, delegates, status labels, and Windows Dark/Light titlebars, with borderless Dark/Light Sidebar header lockups.
- **Model Rules (Multi-Model & Multi-Account)**: Dedicated **Model Rules** view with a compact 5-column table, `ToggleSwitch` activation, right-click Edit/Delete menu, clickable summaries opening searchable detail dialogs (for Model Patterns, Target Accounts, and Available Models), quick numeric + micro-stepper priority ordering across Rules, Rule Editor, and Target Accounts popups, A-Z auto-sorted model lists, account-scoped model querying, multi-model selection (`contains`, `exact`, `regex`), unsupported-account indicators, ordered multi-account pools (`priority` or `round_robin` with per-rule or global-inherited `requests_per_account`), global account deactivation sync (disabling an account in **Accounts** immediately excludes it from Model Rules routing), persisted rule rotation state, cyclic failover, and global fallback control.
- **Dual-Track Subagent Routing**: Assigns newly spawned subagents to separate accounts with intra-task affinity to avoid exhausting the primary account quota.
- **Batch Reset Countdown Trigger**: Includes a **Start Reset** button in **Accounts** with a model selector dialog (remembering your chosen model, loading recent or live account models, and supporting optional force-send) to wake up reset countdowns across all accounts (including inactive accounts) using 1 minimal request while automatically skipping exhausted `0%` or already-ticking accounts.
- **Token Analytics & Dated SQLite Logs**: Stores structured dated logs directly in SQLite (`antigravity.db`) and renders all Launcher timestamps (**Logs**, **Full Log**, Dashboard Activity, and Quota refresh status) using your OS regional Short Date + Long Time format with both locale-aware and ISO search (and raw `proxy.log` text output removed), alongside SQL-aggregated `Sent`, `Received`, and `Cached` token metrics across 24H / 7D / 30D / All Time.
- **Memory & Runtime Efficiency**: WAL-mode SQLite with bounded memory pragmas, O(1) revision-gated polling (`meta` revision counters), visibility- and active-tab-aware UI refresh, and automatic log retention pruning (`log_retention_days` plus a 10,000-row cap).

---

## CLI Quick Reference

```bash
python3 launcher/main.py --help
python3 launcher/main.py --list
python3 launcher/main.py --add-google
python3 launcher/main.py --refresh-quota
python3 launcher/main.py --requests-per-account 10
python3 launcher/main.py --toggle <ACCOUNT_EMAIL_OR_ID>
python3 launcher/main.py --backup [optional_output_path]
python3 launcher/main.py --restore <backup_file.zip> [--restore-mode replace|merge]
python3 launcher/main.py --install-cert
python3 launcher/main.py --stop-proxy
python3 launcher/main.py --launch
```

---

## Persistence & Security

- **Protected User Data Directory**: Accounts, profiles, settings, token metrics, rotator state, and structured logs live outside the repository in a unified WAL-mode SQLite database (`antigravity.db`) inside `%APPDATA%\antigravity-launcher` (Windows) or `~/.config/antigravity-launcher` (Linux) with zero external database dependencies, automatic one-time migration of legacy JSON files into `legacy_json_backup/`, Root CA certificates in `certs/`, and portable plain-JSON `.zip` backup/restore (manifest v2.1, compatible with v2.0).
- **Loopback Isolation & Control Protection**: Local TLS interception binds strictly to `127.0.0.1:20130`, `CONNECT` tunneling restricts targets to port `443` and rejects private/loopback/DNS-resolved internal IPs, proxy interception and PAC routing are anchored strictly to `.googleapis.com` AI hosts, proxy-enabled app/IDE launches fail closed when neither SPKI pinning nor a trusted Root CA is available, backup restore constrains profile directories strictly inside the profiles base directory, RichText status labels escape dynamic values, local control and OAuth endpoints enforce same-origin + `X-Antigravity-Control` CSRF checks (with loopback control bypassing `HTTP_PROXY`/`HTTPS_PROXY`), and upstream quota/API calls verify TLS certificates via `certifi`.
- **Zero Data Collection**: No external telemetry or analytics.

---

## License

Distributed under the MIT License. Copyright © 2026 JunMystery.
