<p align="center">
  <img src="outputs/ferry/ferry.svg" alt="Ferry logo" width="76" height="76">
</p>

<h1 align="center">Ferry</h1>

<p align="center">
  <strong>AI-aware Linux &amp; Windows desktop proxy &amp; route failover manager for Gemini (Antigravity), Claude, and GPT (Codex).</strong><br>
  Dual-endpoint service probes · Kernel TCP retransmission filtering · Automatic Mihomo ↔ sing-box core failover
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <a href="https://github.com/Nexus-H313/ai-route/releases"><img src="https://img.shields.io/github/v/release/Nexus-H313/ai-route?style=flat-square" alt="Release"></a>
  <img src="https://img.shields.io/badge/platform-Ubuntu%20Linux%20%7C%20Windows%20x86--64-E95420?style=flat-square" alt="Ubuntu Linux | Windows x86-64">
  <img src="https://img.shields.io/badge/cores-Mihomo%20%2B%20sing--box-0068D6?style=flat-square" alt="Mihomo + sing-box">
</p>

<p align="center">
  <img src="docs/screenshots/home.png" alt="Ferry Dashboard showing Gemini, Claude, and GPT/Codex primary/standby routes and 1-hour latency trend charts with automatic failover recovery" width="960">
</p>

---

## Why Ferry?

Generic Clash / sing-box clients pick routes with `generate_204` ping checks. That breaks constantly for AI coding and chat workflows: a node can reply to `204` in 40 ms while still returning **geo-blocks, Cloudflare challenges, 403 auth blocks, or 25% TCP packet loss** that stalls streaming model output.

**Ferry** merges multiple Clash / Mihomo subscriptions into one local desktop proxy and continuously scores, ranks, and fails over **independent primary & standby routes** for **Gemini (including Antigravity)**, **Claude**, and **GPT (including Codex)** based on your own machine's live network conditions.

| Capability | Typical Clash / sing-box GUI | **Ferry** |
| :--- | :--- | :--- |
| Route health check | Generic HTTP `204` / ICMP latency | **Credential-free dual-endpoint AI validation** (web + model auth endpoints, geo-block & challenge detection) |
| Packet loss / stalled streams | Not measured | **Per-PID kernel `TCP_INFO` retransmission sampling (`ss`)**; disqualifies high-retrans routes (≥ 15%) |
| Per-AI isolation | Shared global/manual group | **Independent primary, standby, history & geo-affinity** for Gemini, Claude, and GPT/Codex |
| Core crash / forwarding hang | Manual core switch | **Automatic Mihomo ↔ sing-box failover** with 2-round parallel verification, active-transfer deferral & rollback |
| Application fault triggers | Polling only | Watches **proxy dial failures** & **Antigravity transport logs** to trigger immediate re-probes |

---

## Screenshots

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="docs/screenshots/ranking.png" alt="Ferry per-AI route ranking with P90 latency, success rate, exit country, and TCP retransmission ratio">
      <p align="center"><sub><strong>Per-AI Route Ranking &amp; TCP Retransmission</strong> — Dual-endpoint P90 latency, exit country, low/high retransmission grading, and automatic failover.</sub></p>
    </td>
    <td width="50%" valign="top">
      <img src="docs/screenshots/proxy.png" alt="Ferry Local Proxy & Dual-Core Mihomo vs sing-box parallel benchmark and handover">
      <p align="center"><sub><strong>Local Proxy &amp; Dual-Core Takeover</strong> — GNOME system proxy takeover, split routing, and side-by-side Mihomo vs. sing-box verification.</sub></p>
    </td>
  </tr>
</table>

---

## Key Features

- **Real AI Endpoint Probing (Zero Credentials Sent)**
  - **Gemini / Antigravity**: validates Gemini web document (stripping `<script>`/`<style>` to avoid false positives) + Antigravity unauthenticated 401 JSON schema.
  - **Claude**: validates `claude.ai/robots.txt` + Anthropic Messages API unauthenticated error schema, plus optional on-demand exit IP / DNS / WebRTC / browser environment diagnostics.
  - **GPT / Codex**: validates ChatGPT homepage + Codex Responses unauthenticated JSON response.
- **TCP Retransmission & Speed-First Route Scoring**
  - Finalist checks launch isolated temporary listeners per node and poll Linux `ss` `TCP_INFO` counters (`bytes_sent` / `bytes_retrans`) to separate relay loss even when nodes share an entry host.
  - Automatically fails over on consecutive endpoint failures, sustained high TCP retransmission (≥ 15%), or clearly faster ready candidates (≥ 20% & ≥ 0.20 s score improvement across 2 consecutive rounds), preferring same-region peers when healthy and crossing regions when slow (> 2.5 s) or down.
- **Dual-Core (`Mihomo` + `sing-box`) Auto-Recovery**
  - Runs **Mihomo** by default and bundles **sing-box** as a verified hot standby.
  - On repeated live proxy failures, Ferry benchmarks candidates on the backup core over ephemeral ports for two rounds, defers handover while active connections are transferring data, verifies SOCKS5 + live endpoints after switching, and rolls back automatically if verification fails.
- **Multi-Subscription Merge & Analytics**
  - Import via **URL**, **local YAML**, **image / webcam QR code** (bundled minimal C `quirc` decoder, processed locally), or directly from existing **Clash Verge Rev** remote profiles.
  - Tracks per-provider quota/expiry, 1/7/30-day multi-provider reliability & traffic comparison (SQLite WAL), and recent per-application connection attribution.
- **Ubuntu GNOME & Linux Security Hygiene**
  - AppIndicator tray icon (close-to-tray, live power button synced to `systemd --user` state, clean direct fallback on stop/crash).
  - Automatic GNOME system proxy takeover, D-Bus activation environment sync, Antigravity `.desktop` launcher sync, and live uplink/DNS hot-reload when switching Wi-Fi/Ethernet or on IPv6-only networks.
  - Core configs and per-probe credentials are passed via `memfd_create` (`/proc/self/fd/...`) and `curl --config -` stdin without touching disk; strict YAML alias/field sanitization; SHA-256 verification for bundled cores and mainland/LAN rulesets.

> **Note:** Route switching applies to new connections; already-interrupted streaming model outputs still need to be retried by the client.

---

## Installation

Download the release archive for your platform from [Releases](https://github.com/Nexus-H313/ai-route/releases):

### Linux x86-64 (Ubuntu / Debian Desktop)

- **`.deb` Package (Recommended for Ubuntu / Debian)**: automatically resolves all GTK3/Python dependencies, registers desktop &amp; user `systemd` integration, and supports SHA-256 verified one-click upgrades via system polkit (`pkexec`):

```sh
sudo apt install ./ferry-linux-x86_64.deb
ferry gui
```

- **User-space Archive (No `sudo`, built-in SHA-256 one-click auto-update)**:

```sh
tar -xzf ferry-linux-x86_64.tar.gz
cd ferry
./install.sh
ferry gui
```

Both GNOME (`gsettings`) and KDE Plasma (`kioslaverc`) system proxy takeover are supported. To uninstall the user-space edition cleanly (preserving subscriptions unless `--purge` is passed), run `ferry uninstall`.

### Windows x86-64 (Windows 10 / 11)

- **Installer (Recommended)**: download `ferry-windows-x86_64-setup.exe` and double-click to install (per-user install to `%LOCALAPPDATA%\Programs\Ferry` with no UAC admin prompt, creates Start Menu and Desktop shortcuts, cleanly uninstallable from Windows Settings).
- **Portable Zip**: extract `ferry-windows-x86_64.zip` and run `Ferry\Ferry.exe` directly — no Python installation required.

The Windows edition bundles the PySide6 (Qt6) desktop UI, system tray (close-to-tray &amp; optional silent minimized autostart on login), verified Mihomo &amp; sing-box cores, local QR image decoder, Win32 Job Object child-process cleanup, automatic Windows proxy &amp; user `HTTP_PROXY`/`HTTPS_PROXY` sync (for Antigravity and CLI tools), and built-in SHA-256 verified auto-updates.

> **Windows First-Run Notes:**
> - Because binaries are currently unsigned, Windows SmartScreen may show *"Windows protected your PC"* on first launch — click **More info → Run anyway**.
> - After enabling **Start Proxy** for the first time, restart any already-open **Antigravity** window or terminal so it picks up the synced `HTTP_PROXY`/`HTTPS_PROXY` user environment variables.
> - User subscriptions and history persist in `%LOCALAPPDATA%\Ferry` across upgrades.

1. Open **Subscriptions** (`订阅管理`) and add one or more Clash / Mihomo sources via URL, local YAML file, or QR code (image or Linux webcam).
2. Click **Start Proxy** (`启动代理`) in the header bar or tray menu. Ferry starts the local proxy (default `127.0.0.1:8899`, auto-picks and remembers a free port if occupied), takes over the GNOME / Windows system proxy, and begins background route selection.
3. AI traffic routes through each service's own selector (`Gemini`, `Claude`, `GPT/Codex`), LAN &amp; China mainland rules go direct, and general traffic follows Gemini by default (switchable to Claude or GPT/Codex anytime).

See the [full Chinese user guide](outputs/ferry/使用说明.md) for CLI commands, supported protocols, dependencies, and detailed scoring rules.

---

## Run from Source & Testing

Application sources live in [`outputs/ferry/`](outputs/ferry/) and regression tests live in [`work/`](work/). Release tarballs already include verified `mihomo` and `sing-box` binaries. From a fresh Git checkout, fetch the exact SHA-256 verified cores before installing:

```sh
(
  set -eu
  cd outputs/ferry/runtime
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  curl -fL --retry 2 -o "$tmp/mihomo.gz" https://github.com/MetaCubeX/mihomo/releases/download/v1.19.33/mihomo-linux-amd64-compatible-v1.19.33.gz
  (cd "$tmp" && echo '386508bfb1c72c43b6a0eda73708ecdce82546581b0ebcb16366c53757c622b6  mihomo.gz' | sha256sum -c -)
  gzip -dc "$tmp/mihomo.gz" > "$tmp/mihomo"
  curl -fL --retry 2 -o "$tmp/sing-box.tar.gz" https://github.com/SagerNet/sing-box/releases/download/v1.14.7/sing-box-1.14.7-linux-amd64.tar.gz
  (cd "$tmp" && echo 'f75e976ec0159c7d4734708d66247303a3f5c923614aa37c5764bfd82e57b97a  sing-box.tar.gz' | sha256sum -c -)
  tar -xOzf "$tmp/sing-box.tar.gz" sing-box-1.14.7-linux-amd64/sing-box > "$tmp/sing-box"
  cp qr-decode "$tmp/"
  (cd "$tmp" && sha256sum -c -) < SHA256SUMS
  install -m 755 "$tmp/sing-box" ./sing-box
  install -m 755 "$tmp/mihomo" ./mihomo
)
./outputs/ferry/install.sh
```

Run the full automated regression suite (181 tests, including headless GTK UI tests under `Xvfb` + isolated D-Bus, with zero host network dependency):

```sh
./work/run-tests.sh
```

Test environment requires `xvfb`, `xauth`, and `dbus-run-session`.

## Third-Party Attributions

- Proxy cores & QR decoder licenses: [`outputs/ferry/runtime/来源.md`](outputs/ferry/runtime/来源.md)
- Brand icons & licenses: [`outputs/ferry/brand/SOURCES.md`](outputs/ferry/brand/SOURCES.md)
