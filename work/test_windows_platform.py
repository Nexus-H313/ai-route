"""Cross-platform Windows backend, proxy, supervisor and PySide6 GUI tests."""
import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "outputs/ferry"
sys.path.insert(0, str(SRC))

import core_runtime
import platform_ops
import pool_faults
import probe
import qr_import
import route_tool
import storage
import subscription as sub
import subscription_parser
import win_proxy
import win_supervisor

HAS_PYSIDE6 = importlib.util.find_spec("PySide6") is not None


class MemoryRegistry:
    def __init__(self):
        self.data = {"ProxyEnable": 0, "ProxyServer": "", "ProxyOverride": ""}
        self.env = {}
        self.notified = 0

    def read(self):
        return dict(self.data)

    def write(self, updates):
        self.data.update(updates)
        self.notified += 1

    def read_env(self):
        return dict(self.env)

    def write_env(self, updates):
        for k, v in updates.items():
            if v is None:
                self.env.pop(k, None)
            else:
                self.env[k] = v


class WindowsPlatformTest(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=self.temp, LOCALAPPDATA=self.temp, APPDATA=self.temp))
        self.stack.enter_context(patch.object(route_tool, "STATE", Path(self.temp) / "ferry"))

    def test_parse_win_uplink_prefers_physical_ipv4_over_virtual_and_supports_ipv6(self):
        raw = json.dumps([
            {"Alias": "vEthernet (WSL)", "Description": "Hyper-V Virtual Ethernet Adapter",
             "Metric": 5, "Family": 4, "Dns": ["172.20.0.1"]},
            {"Alias": "Mihomo", "Description": "Wintun Userspace Tunnel",
             "Metric": 1, "Family": 4, "Dns": ["198.18.0.2"]},
            {"Alias": "WLAN", "Description": "Intel Wi-Fi 6E AX211",
             "Metric": 35, "Family": 4, "Dns": ["192.168.1.1", "fe80::1%12"]},
            {"Alias": "Ethernet", "Description": "Realtek PCIe GbE",
             "Metric": 20, "Family": 4, "Dns": ["10.0.0.1"]},
        ])
        iface, dns = platform_ops.parse_win_uplink_json(raw)
        self.assertEqual(iface, "Ethernet")
        self.assertEqual(dns, ["10.0.0.1"])

        v6_raw = json.dumps({
            "Alias": "WLAN", "Description": "Intel Wi-Fi",
            "Metric": 30, "Family": 6, "Dns": ["2001:4860:4860::8888", "fe80::1%8"],
        })
        iface6, dns6 = platform_ops.parse_win_uplink_json(v6_raw)
        self.assertEqual(iface6, "WLAN")
        self.assertEqual(dns6, ["2001:4860:4860::8888"])

        clash_tun_raw = json.dumps([
            {"Alias": "Meta", "Description": "Meta Tunnel", "NextHop": "198.18.0.2",
             "Metric": 0, "Family": 4, "Dns": ["198.18.0.2", "fdfe:dcba:9876::2"]},
            {"Alias": "Meta", "Description": "Meta Tunnel", "NextHop": "fdfe:dcba:9876::2",
             "Metric": 0, "Family": 6, "Dns": ["198.18.0.2", "fdfe:dcba:9876::2"]},
            {"Alias": "WLAN", "Description": "Intel(R) Wi-Fi 6E AX211", "NextHop": "192.168.1.1",
             "Metric": 30, "Family": 4, "Dns": ["192.168.1.1", "fe80::1"]},
        ])
        iface_phys, dns_phys = platform_ops.parse_win_uplink_json(clash_tun_raw)
        self.assertEqual(iface_phys, "WLAN")
        self.assertEqual(dns_phys, ["192.168.1.1"])
        self.assertTrue(platform_ops._is_virtual_ip("198.18.0.89"))
        self.assertTrue(platform_ops._is_virtual_ip("2001:2::57"))
        self.assertTrue(platform_ops._is_virtual_ip("fdfe:dcba:9876::2"))
        self.assertFalse(platform_ops._is_virtual_ip("104.25.244.197"))
        self.assertFalse(platform_ops._is_virtual_ip("2606:4700::1"))

    def test_win_proxy_claim_detect_external_and_direct_cleanup(self):
        reg = MemoryRegistry()
        sub.write_private("power.json", {"enabled": True})
        with patch.object(win_proxy, "backend", return_value=reg), patch.object(
                sub, "enabled", return_value=True), patch.object(
                sub, "proxy_port", return_value=8899), patch.object(
                sub, "wait_ready"):
            self.assertEqual(win_proxy.status(), "off")
            msg = win_proxy.claim()
            self.assertIn("接管", msg)
            self.assertEqual(reg.data["ProxyEnable"], 1)
            self.assertEqual(reg.data["ProxyServer"], "127.0.0.1:8899")
            self.assertEqual(reg.env.get("HTTPS_PROXY"), "http://127.0.0.1:8899")
            self.assertEqual(reg.env.get("HTTP_PROXY"), "http://127.0.0.1:8899")
            self.assertEqual(reg.notified, 1)
            self.assertEqual(win_proxy.status(), "on")

            reg.data["ProxyServer"] = "127.0.0.1:7890"
            self.assertEqual(win_proxy.status(), "external")

            win_proxy.claim()
            self.assertEqual(reg.data["ProxyServer"], "127.0.0.1:8899")
            self.assertEqual(win_proxy.status(), "on")

            win_proxy.direct()
            self.assertEqual(reg.data["ProxyEnable"], 0)
            self.assertNotIn("HTTPS_PROXY", reg.env)
            self.assertEqual(win_proxy.status(), "off")
            self.assertIsNone(win_proxy.backup())

            # Do not clobber another proxy (e.g. Clash) if user switched away from Ferry.
            win_proxy.claim()
            reg.data["ProxyServer"] = "127.0.0.1:7897"
            reg.data["ProxyEnable"] = 1
            win_proxy.direct(force=True)
            self.assertEqual(reg.data["ProxyEnable"], 1)
            self.assertIsNone(win_proxy.backup())

    def test_windows_mihomo_config_uses_loopback_http_controller(self):
        doc = sub.pool("win-sub", [{
            "id": "win-sub", "label": "我的", "url": "https://example.test/sub",
            "nodes": [{"name": "NodeA", "type": "http", "server": "198.51.100.1", "port": 8080}],
            "skipped": 0, "updated": 1, "attempt": 0, "prefix": False,
        }])
        with patch.object(platform_ops, "IS_WINDOWS", True):
            cfg = sub.config(doc, uplink={"interface": "WLAN", "dns": ["192.168.1.1"]})
            self.assertIn("external-controller", cfg)
            self.assertTrue(cfg["external-controller"].startswith("127.0.0.1:"))
            self.assertTrue(cfg.get("secret"))
            self.assertNotIn("external-controller-unix", cfg)
            self.assertEqual(cfg["interface-name"], "WLAN")
            saved = sub.engine_state()
            self.assertTrue(sub._uses_http_controller(saved))

    def test_core_runtime_resolves_exe_suffix_on_windows(self):
        fake_root = Path(self.temp) / "bundle"
        (fake_root / "runtime").mkdir(parents=True)
        (fake_root / "runtime/mihomo.exe").write_bytes(b"MZ")
        with patch.object(platform_ops, "IS_WINDOWS", True), patch.object(
                platform_ops, "resource_dir", return_value=fake_root):
            self.assertEqual(core_runtime.binary("mihomo"), str(fake_root / "runtime/mihomo.exe"))

    def test_lock_file_roundtrip(self):
        lock_path = Path(self.temp) / "test.lock"
        with platform_ops.lock_file(lock_path, wait=True):
            self.assertTrue(lock_path.exists())

    def test_win_supervisor_start_and_stop_lifecycle(self):
        sup = win_supervisor.Supervisor()

        class FakeProc:
            def __init__(self):
                self.alive = True

            def poll(self):
                return None if self.alive else 0

            def terminate(self):
                self.alive = False

            def wait(self, timeout=None):
                self.alive = False
                return 0

        doc = sub.pool("win-sub", [{
            "id": "win-sub", "label": "我的", "url": "https://example.test/sub",
            "nodes": [{"name": "NodeA", "type": "http", "server": "198.51.100.1", "port": 8080}],
            "skipped": 0, "updated": 1, "attempt": 0, "prefix": False,
        }])
        fake_proc = FakeProc()
        with patch.object(platform_ops, "IS_WINDOWS", True), patch.object(
                sub, "current_uplink", return_value={"interface": "WLAN", "dns": []}), patch.object(
                sub, "core_args", return_value=["mihomo.exe", "-f", "cfg"]), patch.object(
                sub, "wait_ready"), patch.object(
                sup, "_wait_listener"), patch.object(
                win_supervisor.subprocess, "Popen", return_value=fake_proc), patch.object(
                sup, "_start_workers"):
            sub.save(doc)
            sub.write_private("power.json", {"enabled": True})
            sup.start_proxy()
            self.assertEqual(sup.runtime_state(), "running")
            sup.stop_proxy()
            self.assertEqual(sup.runtime_state(), "stopped")
            self.assertFalse(fake_proc.alive)

    def test_runtime_state_does_not_block_on_lock(self):
        import threading
        sup = win_supervisor.Supervisor()
        sup._state = "starting"
        sup._lock.acquire()
        observed = []
        try:
            thread = threading.Thread(target=lambda: observed.append(sup.runtime_state()))
            thread.start()
            thread.join(timeout=0.5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(observed, ["starting"])
        finally:
            sup._lock.release()

    def test_uninstall_cleanup_releases_proxy_and_autostart(self):
        import ferry_win
        with patch.object(win_proxy, "direct") as mock_direct, patch.object(
                platform_ops, "set_autostart") as mock_auto:
            self.assertEqual(ferry_win._uninstall_cleanup(), 0)
            mock_direct.assert_called_once_with()
            mock_auto.assert_called_once_with(False)

    def test_inno_setup_script_has_utf8_bom_and_user_install_flags(self):
        iss = SRC / "ferry_win.iss"
        raw = iss.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "ferry_win.iss must start with UTF-8 BOM for Inno Setup 6")
        text = raw.decode("utf-8-sig")
        self.assertIn("PrivilegesRequired=lowest", text)
        self.assertIn("--uninstall-cleanup", text)
        self.assertIn("CurUninstallStepChanged", text)
        self.assertIn("ShouldRelaunchAfterSilent", text)
        self.assertIn(r"_internal\runtime\mihomo.exe", text)

    def test_win_updater_version_comparison_and_checksums(self):
        import win_updater
        self.assertTrue(win_updater.is_newer("0.4.2", "0.4.1"))
        self.assertTrue(win_updater.is_newer("v0.4.2", "0.4.2-dev"))
        self.assertTrue(win_updater.is_newer("1.0.0", "0.9.9"))
        self.assertFalse(win_updater.is_newer("0.4.1", "0.4.1"))
        self.assertFalse(win_updater.is_newer("0.4.1", "0.4.2"))
        digest = "a" * 64
        sums = win_updater.parse_checksums(
            f"{digest}  ferry-windows-x86_64-setup.exe\n"
            f"{'b' * 64} *ferry-windows-x86_64.zip\n"
        )
        self.assertEqual(sums["ferry-windows-x86_64-setup.exe"], digest)
        self.assertEqual(sums["ferry-windows-x86_64.zip"], "b" * 64)

    def test_singbox_accepts_vless_with_harmless_vmess_placeholder_fields(self):
        import singbox
        node = {
            "name": "VLESS-Reality",
            "type": "vless",
            "server": "198.51.100.20",
            "port": 443,
            "uuid": "11111111-1111-1111-1111-111111111111",
            "flow": "xtls-rprx-vision",
            "encryption": "none",
            "alterId": 0,
            "cipher": "auto",
            "tls": True,
            "servername": "example.com",
            "client-fingerprint": "chrome",
            "reality-opts": {"public-key": "pubkey", "short-id": "1234"},
            "network": "tcp",
            "udp": True,
        }
        out = singbox.outbound(node, "WLAN")
        self.assertEqual(out["type"], "vless")
        self.assertNotIn("alter_id", out)
        self.assertNotIn("security", out)
        self.assertEqual(out["tls"]["reality"]["public_key"], "pubkey")

        bad_cipher = dict(node, cipher="aes-128-gcm")
        with self.assertRaises(singbox.Unsupported):
            singbox.outbound(bad_cipher, "WLAN")
        bad_alter = dict(node, alterId=1)
        with self.assertRaises(singbox.Unsupported):
            singbox.outbound(bad_alter, "WLAN")

    def test_jms_subscription_quota_parsing_and_download_enrichment(self):
        import io
        import subscription_parser as sp

        jms_url = "https://jmssub.net/members/getsub.php?service=1522029&id=00000000-1111-2222-3333-444444444444&format=clash"
        urls = sp.jms_counter_urls(jms_url)
        self.assertTrue(urls[0].startswith("https://justmysocks.net/members/getbwcounter.php?"))
        self.assertIn("service=1522029", urls[0])
        self.assertIn("id=00000000-1111-2222-3333-444444444444", urls[0])
        self.assertEqual(sp.jms_counter_urls("https://evil.example/members/getsub.php?service=1&id=abc"), [])
        self.assertEqual(sp.jms_counter_urls("https://example.com/sub?token=abc"), [])

        parsed = sp.parse_jms_usage(b'{"monthly_bw_limit_b":1000000000000,"bw_counter_b":66760957,"bw_reset_day_of_month":10}')
        self.assertEqual(parsed, {"total": 1000000000000, "upload": 0, "download": 66760957, "reset_day": 10})
        self.assertEqual(sp.parse_jms_usage(b"not-json"), {})

        yaml_body = b"proxies:\n  - {name: jms-1, type: ss, server: 1.2.3.4, port: 443, cipher: aes-256-gcm, password: x}\n"
        bw_body = b'{"monthly_bw_limit_b":500000000000,"bw_counter_b":104857600,"bw_reset_day_of_month":10}'

        class _Resp(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.headers = {}
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_open(req, timeout=15):
            if "getbwcounter.php" in req.full_url:
                return _Resp(bw_body)
            return _Resp(yaml_body)

        usage = {}
        nodes, skipped = sp.download(jms_url, usage=usage, open_fn=fake_open)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(skipped, 0)
        self.assertEqual(usage, {"total": 500000000000, "upload": 0, "download": 104857600, "reset_day": 10})

    def test_win_updater_state_preferences_and_download_verification(self):
        import hashlib
        import http.server
        import threading
        import win_updater

        with patch.object(platform_ops, "IS_WINDOWS", True):
            self.assertIn("--minimized", platform_ops.autostart_command())
            self.assertEqual(
                platform_ops.win_app_name(r"C:\Users\u\AppData\Local\Programs\Antigravity\resources\language_server.exe"),
                "Antigravity",
            )
            self.assertEqual(platform_ops.win_app_name(r"C:\Program Files\Google\Chrome\Application\chrome.exe"), "Chrome")
            self.assertEqual(platform_ops.win_app_name(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"), "Edge")

            self.assertEqual(win_updater.AUTO_INTERVAL_SECONDS, 6 * 3600)
            self.assertTrue(win_updater.auto_check_enabled())
            self.assertTrue(win_updater.should_auto_check(now=1_700_000_000))
            win_updater._record_check(now=1_700_000_000)
            self.assertFalse(win_updater.should_auto_check(now=1_700_000_100))
            self.assertTrue(win_updater.should_auto_check(now=1_700_000_000 + win_updater.AUTO_INTERVAL_SECONDS))
            win_updater.set_auto_check_enabled(False)
            self.assertFalse(win_updater.should_auto_check(now=1_800_000_000))
            # Prompt tracking: prompt once per version, re-prompt on newer version, respect skip.
            self.assertTrue(win_updater.should_prompt_version("0.4.15"))
            win_updater.set_prompted_version("v0.4.15")
            self.assertEqual(win_updater.prompted_version(), "0.4.15")
            self.assertFalse(win_updater.should_prompt_version("0.4.15"))
            self.assertFalse(win_updater.should_prompt_version("0.4.14"))
            self.assertTrue(win_updater.should_prompt_version("0.4.16"))
            win_updater.set_skipped_version("v0.4.16")
            self.assertEqual(win_updater.skipped_version(), "0.4.16")
            self.assertFalse(win_updater.should_prompt_version("0.4.16"))
            self.assertTrue(win_updater.should_prompt_version("0.4.17"))

        payload = b"MZ-fake-ferry-installer-payload" * 1024
        good_sha = hashlib.sha256(payload).hexdigest()
        bad_sha = "0" * 64
        files = {
            "/setup.exe": payload,
            "/SHA256SUMS.txt": f"{good_sha}  {win_updater.SETUP_ASSET}\n".encode("utf-8"),
            "/BADSUMS.txt": f"{bad_sha}  {win_updater.SETUP_ASSET}\n".encode("utf-8"),
        }

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = files.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.stack.callback(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.stack.callback(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        progress_calls = []
        dest = Path(self.temp) / "upd"
        with patch.object(win_updater, "_proxy_candidates", return_value=[{}]):
            out = win_updater.download_and_verify(
                {
                    "tag": "v0.4.2",
                    "setup_url": f"{base}/setup.exe",
                    "checksum_url": f"{base}/SHA256SUMS.txt",
                    "setup_size": len(payload),
                },
                on_progress=lambda stage, done, total: progress_calls.append((stage, done, total)),
                dest_dir=dest,
            )
            self.assertTrue(out.is_file())
            self.assertEqual(out.read_bytes(), payload)
            self.assertTrue(progress_calls)

            with self.assertRaises(win_updater.UpdateError):
                win_updater.download_and_verify(
                    {
                        "tag": "v0.4.3",
                        "setup_url": f"{base}/setup.exe",
                        "checksum_url": f"{base}/BADSUMS.txt",
                    },
                    dest_dir=dest / "bad",
                )
            self.assertFalse((dest / "bad" / f"{win_updater.SETUP_ASSET}.part").exists())


@unittest.skipUnless(HAS_PYSIDE6, "PySide6 is not installed in this Python environment")
class QtGuiSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=self.temp, LOCALAPPDATA=self.temp, APPDATA=self.temp))
        self.stack.enter_context(patch.object(route_tool, "STATE", Path(self.temp) / "ferry"))

    def test_qt_displays_region_refusal_even_with_successful_anonymous_probes(self):
        import qt_app
        now = time.time()
        row = {"name":"node", "samples":6, "rate":1.0, "score":0.3, "primary":0.3,
               "secondary":0.2, "ready":False, "error":"region-block"}
        storage.save_json("report.json", {"preset":"gemini", "checked":now, "current":"node",
                          "last_full":now, "line_count":1, "table":[row]})
        with patch.object(qt_app.power, "managed_unit", return_value=None):
            win = qt_app.FerryMainWindow()
            try:
                win.open_service("gemini")
                page = win.service_page
                self.assertIn("地区受限", page.mode_chip.text())
                self.assertIn("地区受限", page.table.item(0,1).text())
            finally:
                win.timer.stop()
                if win.tray is not None:
                    win.tray.hide()
                win.close()

    def test_qt_management_page_shows_paused_status_for_exhausted_subscription(self):
        import qt_app
        import qt_views
        from PySide6.QtWidgets import QLabel

        now = time.time()
        doc = sub.pool("qt-p1", [
            {"id": "sa", "label": "已耗尽机场", "url": "https://a.invalid/sub",
             "nodes": [{"name": "A1", "type": "http", "server": "127.0.0.1", "port": 8081}],
             "skipped": 0, "updated": now, "attempt": 0, "prefix": False,
             "usage": {"upload": 60, "download": 40, "total": 100, "expire": 0}},
            {"id": "sb", "label": "可用机场", "url": "https://b.invalid/sub",
             "nodes": [{"name": "B1", "type": "http", "server": "127.0.0.1", "port": 8082}],
             "skipped": 0, "updated": now, "attempt": 0, "prefix": True,
             "usage": {"upload": 10, "download": 10, "total": 100, "expire": 0}},
        ])
        sub.write_private("power.json", {"enabled": False})
        sub.save(doc)
        qt_views._SOURCE_CACHE["stamp"] = object()
        with patch.object(qt_app.power, "managed_unit", return_value=None):
            win = qt_app.FerryMainWindow()
            try:
                win.navigate("sources")
                win.sources_page.refresh()
                self.assertIn("已自动暂停 1 份", win.sources_page.summary_lbl.text())
                texts = [lbl.text() for lbl in win.sources_page.findChildren(QLabel)]
                self.assertTrue(any("流量已用尽 · 已自动暂停线路" in t for t in texts), texts)
                # Manual disable toggle appears per source and keeps sole enabled source active with bounce-back.
                self.assertEqual(set(win.sources_page._row_switches), {"已耗尽机场", "可用机场"})
                self.assertTrue(win.sources_page._row_switches["已耗尽机场"].isEnabled())
                self.assertTrue(win.sources_page._row_switches["可用机场"].isEnabled())
                doc_paused = sub.pool("qt-p1", [
                    {**doc["sources"][0], "usage": {"upload": 0, "download": 0, "total": 100, "expire": 0}},
                    {**doc["sources"][1], "enabled": False},
                ])
                sub.save(doc_paused)
                qt_views._SOURCE_CACHE["stamp"] = object()
                win.sources_page.stamp = object()
                win.sources_page.refresh()
                self.assertIn("已手动暂停 1 份", win.sources_page.summary_lbl.text())
                self.assertTrue(win.sources_page._row_switches["已耗尽机场"].isEnabled())
                self.assertTrue(win.sources_page._row_switches["已耗尽机场"].isChecked())
                self.assertTrue(win.sources_page._row_switches["可用机场"].isEnabled())
                self.assertFalse(win.sources_page._row_switches["可用机场"].isChecked())
                win.sources_page._row_switches["已耗尽机场"].setChecked(False)
                self.assertTrue(win.sources_page._row_switches["已耗尽机场"].isChecked())
                self.assertIn("至少需要保留一份", win.sources_page.feedback.text())
                # ProxyPage shows decoupled general traffic options including low_cost, paused source and fixed node.
                win.proxy_page.refresh()
                follow_keys = [win.proxy_page.follow_combo.itemData(i)
                               for i in range(win.proxy_page.follow_combo.count())]
                self.assertIn("low_cost", follow_keys)
                self.assertIn("source:sb", follow_keys)
                self.assertIn("node", follow_keys)
            finally:
                win.timer.stop()
                if win.tray is not None:
                    win.tray.hide()
                win.close()

    def test_qt_main_window_navigates_all_pages_and_renders_report(self):
        import qt_app
        import qt_theme

        now = time.time()
        storage.save_json("report.json", {
            "preset": "gemini", "context": "ctx", "checked": now, "last_full": now,
            "current": "HK-01", "standby": "SG-01", "line_count": 2, "reason": "线路稳定",
            "trend": [{"ts": now - 120, "seconds": 0.45, "node": "HK-01"},
                      {"ts": now - 60, "seconds": None, "node": "HK-01"},
                      {"ts": now, "seconds": 0.38, "node": "HK-01"}],
            "table": [
                {"name": "HK-01", "samples": 4, "rate": 1.0, "primary": 0.4, "secondary": 0.5,
                 "gemini": 0.4, "antigravity": 0.5, "score": 0.5, "ready": True, "signature": "s1",
                 "country": "HK", "error": ""},
                {"name": "SG-01", "samples": 4, "rate": 1.0, "primary": 0.6, "secondary": 0.7,
                 "gemini": 0.6, "antigravity": 0.7, "score": 0.7, "ready": True, "signature": "s2",
                 "country": "SG", "error": ""},
            ],
        })
        with patch.object(qt_app.power, "managed_unit", return_value=None):
            win = qt_app.FerryMainWindow()
            try:
                self.assertIn("QMainWindow", qt_theme.stylesheet("dark"))
                self.assertIn("QMainWindow", qt_theme.stylesheet("light"))
                for page in ("home", "service:gemini", "service:claude", "service:openai",
                             "sources", "proxy", "connections", "stats", "settings"):
                    win.navigate(page)
                win.open_service("gemini")
                self.assertEqual(win.service_page.table.rowCount(), 2)
                self.assertEqual(win.service_page.current_lbl.text(), "HK-01")
                self.assertEqual(len(win.home_page.plots["gemini"].points), 3)
                # Ensure no table uses ResizeToContents (causes O(N^2) UI freezes on 500 rows).
                from PySide6.QtWidgets import QHeaderView
                for table in (win.service_page.table, win.connections_page.table,
                              win.stats_page.table, win.stats_page.app_table):
                    hdr = table.horizontalHeader()
                    for col in range(table.columnCount()):
                        self.assertNotEqual(hdr.sectionResizeMode(col), QHeaderView.ResizeMode.ResizeToContents)
                # Switch StatsPage to per-app traffic tab and render rows cleanly.
                win.stats_page.mode_seg._buttons["apps"].click()
                self.assertIs(win.stats_page.table_stack.currentWidget(), win.stats_page.app_table)
                win.stats_page._app_rows = [
                    {"app": "Chrome", "connections": 12, "upload": 1024, "download": 9216, "bytes": 10240, "share": 0.75},
                    {"app": "Antigravity", "connections": 4, "upload": 2048, "download": 1365, "bytes": 3413, "share": 0.25},
                ]
                win.stats_page._app_began = now
                win.stats_page._render()
                self.assertEqual(win.stats_page.card1_title.text(), "流量最高应用")
                self.assertEqual(win.stats_page.app_table.item(0, 0).text(), "Chrome")
                win.stats_page.mode_seg._buttons["sources"].click()
                # Per-service background check switches and follow hint in SettingsPage.
                self.assertEqual(set(win.settings_page.check_switches), {"gemini", "claude", "openai"})
                storage.set_preference("check_gemini", False)
                with patch.object(sub, "enabled", return_value=True), \
                        patch.object(sub, "general_follow", return_value="gemini"):
                    route_tool.set_scheduled(True)
                    win.settings_page.refresh()
                    self.assertFalse(win.settings_page.check_switches["gemini"].isChecked())
                    self.assertIn("Gemini", win.settings_page.follow_hint.text())
                storage.set_preference("check_gemini", True)
                # Cost preference combo syncs and persists cleanly in SettingsPage.
                self.assertEqual(win.settings_page.cost_combo.currentData(), "prefer_low")
                low_only_idx = win.settings_page.cost_combo.findData("low_only")
                self.assertGreaterEqual(low_only_idx, 0)
                win.settings_page.cost_combo.setCurrentIndex(low_only_idx)
                self.assertEqual(storage.preferences()["cost_mode"], "low_only")
                # Non-1x multiplier badge appears in ServicePage ranking status.
                win.service_page._rebuild({
                    "current": "JP x2.0",
                    "table": [
                        {"name": "JP x2.0", "samples": 3, "rate": 1.0, "primary": 0.4, "secondary": 0.4,
                         "ready": True, "multiplier": 2.0, "error": ""},
                        {"name": "HK x0.1", "samples": 3, "rate": 1.0, "primary": 0.8, "secondary": 0.8,
                         "ready": True, "multiplier": 0.1, "error": ""},
                    ],
                })
                self.assertIn("2x", win.service_page.table.item(0, 1).text())
                self.assertIn("0.1x", win.service_page.table.item(1, 1).text())
                # Update badge state should update sidebar/settings without popping modal dialog.
                win.available_update = {"current": "0.4.4", "latest": "0.4.5", "has_update": True}
                win._sync_update_badge()
                if win.settings_page.update_btn is not None:
                    self.assertEqual(win.settings_page.update_btn.text(), "立即更新")
                # Session ending must release Windows proxy without raising.
                with patch.object(qt_app.platform_ops, "IS_WINDOWS", True), \
                        patch.object(win_proxy, "direct") as mock_direct, \
                        patch.object(win_supervisor.get_supervisor(), "shutdown") as mock_shut:
                    win.on_session_ending()
                    mock_direct.assert_called_once_with()
                    mock_shut.assert_called_once_with()
            finally:
                win.timer.stop()
                if win.tray is not None:
                    win.tray.hide()
                win.close()

    def test_service_check_preferences_and_idle_throttling(self):
        import core_recovery
        prefs = storage.preferences()
        self.assertTrue(prefs["check_gemini"])
        self.assertTrue(prefs["check_claude"])
        self.assertTrue(prefs["check_openai"])
        storage.set_preference("check_claude", False)
        self.assertFalse(storage.service_check_enabled("claude"))
        self.assertTrue(storage.service_check_enabled("gemini"))
        with patch.object(core_recovery, "auto_core_enabled", return_value=True), \
                patch.object(core_recovery, "live_service_ok") as live_ok:
            self.assertFalse(core_recovery.automatic_recovery("claude", ["NodeA"], routine=True))
            live_ok.assert_not_called()
        now = 10000
        storage.save_json("recent-connections.json", {
            "checked": now,
            "online": True,
            "rows": [
                {"id": "1", "last": now - 30, "active": False, "app": "Chrome", "group": "普通 → Gemini", "host": "github.com"},
                {"id": "2", "last": now - 10, "active": False, "app": "curl.exe", "group": "GPT/Codex", "host": "chatgpt.com"},
            ],
        })
        prefs = storage.preferences()
        self.assertEqual(route_tool.effective_review_seconds("gemini", prefs, now), prefs["review_seconds"])
        self.assertEqual(route_tool.effective_review_seconds("openai", prefs, now), route_tool.IDLE_REVIEW_SECONDS)

    def test_capped_html_probe_stream_parser_and_validation(self):
        import targets
        raw = (
            b"HTTP/1.1 200 Connection established\r\n\r\n"
            b"HTTP/2 103 Early Hints\r\nLink: </a.js>; rel=preload\r\n\r\n"
            b"HTTP/2 200 \r\ncontent-type: text/html; charset=utf-8\r\n\r\n"
            b"<!doctype html><head><meta property=\"og:site_name\" content=\"Gemini\"></head>"
            b"<script>const err = 'not supported in your region'; "
        )
        parsed = probe._parse_http_stream(raw)
        self.assertIsNotNone(parsed)
        code, ctype, offset = parsed
        self.assertEqual(code, 200)
        self.assertEqual(ctype, "text/html; charset=utf-8")
        gemini_ep = targets.PRESETS["gemini"].endpoints[0]
        self.assertEqual(gemini_ep.max_bytes, 32768)
        self.assertEqual(targets.validate(gemini_ep, code, ctype, raw[offset:]), "")

        # Visible region-block text is still caught even without <title>.
        blocked = b"<html><body><p>Gemini is currently not supported in your region.</p></body></html>"
        self.assertEqual(targets.validate(gemini_ep, 200, "text/html", blocked), "region-block")

        # ChatGPT page validates title within truncated 32 KB window and catches Cloudflare challenge.
        gpt_ep = targets.PRESETS["openai"].endpoints[0]
        self.assertEqual(gpt_ep.max_bytes, 32768)
        self.assertEqual(targets.validate(gpt_ep, 200, "text/html", b"<html><head><title>ChatGPT</title></head>"), "")
        self.assertEqual(targets.validate(gpt_ep, 403, "text/html", b"<html><head><title>Just a moment...</title></head>"), "challenge")

        # Incomplete CONNECT-only buffer waits for real response headers.
        self.assertIsNone(probe._parse_http_stream(b"HTTP/1.1 200 Connection established\r\n\r\n"))

    def test_format_release_notes_strips_install_boilerplate(self):
        import win_updater
        legacy = (
            "Ferry 桌面安装包（Linux x86-64 与 Windows x86-64），内置经校验的 Mihomo。\n\n"
            "- **Windows 10/11 安装版（推荐）**：下载 `ferry-windows-x86_64-setup.exe`\n"
            "- **Windows 10/11 便携绿色版**：下载 `ferry-windows-x86_64.zip`\n"
            "- **Linux (Ubuntu / Debian) `.deb` 安装包（推荐）**：下载 `ferry-linux-x86_64.deb`\n"
            "- **Linux 免 sudo 用户目录版**：解压 `ferry-linux-x86_64.tar.gz`\n\n"
            "## What's Changed\n"
            "- 支持 Just My Socks 额度自动拉取\n"
            "- 新增按服务独立后台检测开关\n\n"
            "**Full Changelog**: https://github.com/Nexus-H313/ai-route/compare/v0.4.16...v0.4.17\n"
        )
        self.assertEqual(
            win_updater.format_release_notes(legacy),
            "- 支持 Just My Socks 额度自动拉取\n- 新增按服务独立后台检测开关",
        )
        boilerplate_only = (
            "Ferry 桌面安装包（Linux x86-64 与 Windows x86-64）\n"
            "- **Windows 10/11 安装版（推荐）**：foo\n"
            "**Full Changelog**: https://example.test/compare\n"
        )
        self.assertEqual(win_updater.format_release_notes(boilerplate_only), "")

    def test_live_capped_html_probe_truncates_large_response(self):
        from targets import Endpoint
        payload = (
            b"<!doctype html><html><head><meta property=\"og:site_name\" content=\"Gemini\"></head><body>"
            + (b"A" * 200_000)
            + b"</body></html>"
        )

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        t = threading.Thread(target=server.handle_request, daemon=True)
        t.start()
        ep = Endpoint("Gemini", f"http://127.0.0.1:{server.server_port}/app", "gemini-page", max_bytes=32768)
        res = probe._request(platform_ops.curl_bin(), server.server_port, "tok", ep, 5)
        t.join(timeout=3)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], 200)


@unittest.skipUnless(platform_ops.IS_WINDOWS, "Real Windows API and binary integration tests")
class WindowsRealIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=self.temp, LOCALAPPDATA=self.temp, APPDATA=self.temp))
        self.stack.enter_context(patch.object(route_tool, "STATE", platform_ops.default_state_dir()))

    def test_real_atomic_write_unicode_and_overwrite(self):
        path = Path(self.temp) / "unicode.json"
        platform_ops.atomic_write_json(path, {"label": "东京节点", "ok": True})
        platform_ops.atomic_write_json(path, {"label": "新加坡节点 — 稳定", "round": 2})
        loaded = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(loaded, {"label": "新加坡节点 — 稳定", "round": 2})

    def test_real_msvcrt_lock_file_exclusivity(self):
        lock_path = Path(self.temp) / "exclusive.lock"
        with platform_ops.lock_file(lock_path, wait=True):
            with self.assertRaises(BlockingIOError):
                with platform_ops.lock_file(lock_path, wait=False):
                    pass
        with platform_ops.lock_file(lock_path, wait=False):
            self.assertTrue(lock_path.exists())

    def test_real_win_apis_uplink_proxy_and_local_apps(self):
        iface, dns = platform_ops.win_uplink_and_dns()
        self.assertIsInstance(iface, str)
        self.assertTrue(iface)
        self.assertIsInstance(dns, list)
        self.assertIn(win_proxy.status(), ("off", "on", "external"))
        apps = platform_ops.win_local_apps(8899)
        self.assertIsInstance(apps, dict)

    def test_real_win_local_apps_detects_ipv6_loopback(self):
        import socket
        srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            srv.bind(("::1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            cli = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            try:
                cli.connect(("::1", port))
                conn, _ = srv.accept()
                try:
                    local_port = cli.getsockname()[1]
                    apps = platform_ops.win_local_apps(port)
                    self.assertIn(("::1", local_port), apps)
                    self.assertEqual(apps[("::1", local_port)][1], "process")
                finally:
                    conn.close()
            finally:
                cli.close()
        finally:
            srv.close()

    def test_real_local_yaml_import_with_unicode(self):
        sample = Path(self.temp) / "sub.yaml"
        sample.write_text(
            "proxies:\n"
            "  - name: 东京测试节点\n"
            "    type: http\n"
            "    server: 198.51.100.1\n"
            "    port: 8080\n",
            encoding="utf-8",
        )
        nodes, skipped = subscription_parser.read_local(sample)
        self.assertEqual(skipped, 0)
        self.assertEqual(nodes[0]["name"], "东京测试节点")

    def test_real_qr_decode_exe_runs_without_missing_dlls(self):
        # 32x32 blank white RGBA buffer should cleanly return None (not crash or miss DLLs).
        result = qr_import.decode_pixels(32, 32, 4, 32 * 4, b"\xff" * (32 * 32 * 4))
        self.assertIsNone(result)

    def test_real_win_job_object_kills_child_on_close(self):
        import subprocess
        job = platform_ops.create_win_kill_job()
        self.assertIsNotNone(job)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_ops.popen_kwargs(),
        )
        try:
            self.assertTrue(platform_ops.assign_win_job(job, int(proc._handle)))
            self.assertIsNone(proc.poll())
            self.assertTrue(platform_ops.close_win_handle(job))
            job = None
            proc.wait(timeout=3)
            self.assertIsNotNone(proc.poll())
        finally:
            if job:
                platform_ops.close_win_handle(job)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

    def _sample_doc(self):
        return sub.pool("win-real", [{
            "id": "win-real", "label": "实测订阅", "url": "https://example.test/sub",
            "nodes": [
                {"name": "HK-实测", "type": "http", "server": "198.51.100.10", "port": 8080},
                {"name": "JP-实测", "type": "http", "server": "198.51.100.11", "port": 8080},
            ],
            "skipped": 0, "updated": 1, "attempt": 0, "prefix": False,
        }])

    def _free_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def test_real_win_local_apps_resolves_current_python_process(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]
        cli = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.addCleanup(cli.close)
        conn, _ = srv.accept()
        self.addCleanup(conn.close)
        local_port = cli.getsockname()[1]
        apps = platform_ops.win_local_apps(port)
        self.assertIn(("127.0.0.1", local_port), apps)
        app_name, basis = apps[("127.0.0.1", local_port)]
        self.assertEqual(basis, "process")
        self.assertIn("python", app_name.lower())

    def test_real_pool_faults_http_stream_on_windows(self):
        secret = "win-test-secret"
        event_line = json.dumps({
            "type": "warning",
            "payload": "[TCP] dial AI-ROUTE-GPT (match DomainSuffix/openai.com) 127.0.0.1:9000 --> api.openai.com:443 error: timeout",
        }) + "\n"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.headers.get("Authorization") != f"Bearer {secret}":
                    self.send_response(401)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(event_line.encode("utf-8"))
                self.wfile.flush()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        t = threading.Thread(target=server.handle_request, daemon=True)
        t.start()
        listener = pool_faults.FaultListener()
        stop = threading.Event()
        listener._follow_http({"port": server.server_port, "secret": secret}, stop)
        t.join(timeout=3)
        self.assertIn("openai", listener.pending)

    def _exercise_real_core(self, engine_name):
        doc = self._sample_doc()
        sub.save(doc)
        sub.write_private("power.json", {"enabled": True})
        port = self._free_port()
        sub.write_private("port.json", port)
        state = sub.ensure_controller_state({"name": engine_name})
        sub.write_engine(state)
        uplink = sub.current_uplink()
        with sub.rendered_file(doc, state, uplink=uplink) as rendered:
            sub.check_file(rendered.name, state)
        sup = win_supervisor.Supervisor()
        self.addCleanup(sup.stop_proxy)
        with patch.object(sup, "_start_workers"):
            sup.start_proxy()
            self.assertEqual(sup.runtime_state(), "running")
            active_port = sub.proxy_port()
            cfg = sub.api_get("/configs")
            self.assertIsInstance(cfg, dict)
            proxies = sub.api_get("/proxies").get("proxies", {})
            self.assertIn("AI-ROUTE", proxies)
            # Verify live selector switching via loopback HTTP Bearer controller.
            sub.api_put("/proxies/AI-ROUTE", {"name": "JP-实测"})
            self.assertEqual(sub.api_get("/proxies/AI-ROUTE").get("now"), "JP-实测")
            # Verify live client TCP connection to mixed port and Windows iphlpapi attribution.
            with socket.create_connection(("127.0.0.1", active_port), timeout=2) as sock:
                local_port = sock.getsockname()[1]
                apps = platform_ops.win_local_apps(active_port)
                self.assertIn(("127.0.0.1", local_port), apps)
            sup.stop_proxy()
            self.assertEqual(sup.runtime_state(), "stopped")

    def test_real_mihomo_exe_check_and_live_http_controller(self):
        self._exercise_real_core("mihomo")

    def test_real_singbox_exe_check_and_live_http_controller(self):
        self._exercise_real_core("sing-box")

    def test_real_probe_request_uses_compatible_windows_curl_flags(self):
        from targets import Endpoint

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"User-agent: *\nDisallow: /private\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        t = threading.Thread(target=server.handle_request, daemon=True)
        t.start()
        endpoint = Endpoint("Test", f"http://127.0.0.1:{server.server_port}/robots.txt", "claude-public")
        res = probe._request(platform_ops.curl_bin(), server.server_port, "tok", endpoint, 5)
        t.join(timeout=3)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], 200)

    def test_real_probe_listeners_mihomo_and_singbox(self):
        uplink = sub.current_uplink()
        nodes = {
            "HK-探测": {"name": "HK-探测", "type": "http", "server": "198.51.100.20", "port": 8080},
        }
        addresses = {"198.51.100.20": "198.51.100.20"}
        for engine_name in ("mihomo", "sing-box"):
            binary = core_runtime.binary(engine_name)
            with probe._listeners(nodes, addresses, uplink["interface"], binary) as (ports, token, pid):
                self.assertIn("HK-探测", ports)
                self.assertTrue(token)
                self.assertGreater(pid, 0)
                with socket.create_connection(("127.0.0.1", ports["HK-探测"]), timeout=2):
                    pass


class SubscriptionQuotaExclusionTest(unittest.TestCase):
    def test_source_unavailable_reason_quota_and_expiry(self):
        now = 1800000000  # 2027-01-15 UTC
        self.assertEqual(sub.source_unavailable_reason({}, now=now), "")
        self.assertEqual(sub.source_unavailable_reason({"usage": {}}, now=now), "")
        # Unlimited (total=0) or partial quota remaining must never be excluded.
        self.assertEqual(sub.source_unavailable_reason({"usage": {"upload": 500, "download": 500, "total": 0}}, now=now), "")
        self.assertEqual(sub.source_unavailable_reason({"usage": {"upload": 40, "download": 59, "total": 100, "expire": 0}}, now=now), "")
        self.assertEqual(sub.source_unavailable_reason({"usage": {"remaining": 1}}, now=now), "")
        # Exhausted via total or remaining.
        self.assertEqual(sub.source_unavailable_reason({"usage": {"upload": 40, "download": 60, "total": 100}}, now=now), "exhausted")
        self.assertEqual(sub.source_unavailable_reason({"usage": {"download": 100, "total": 100}}, now=now), "exhausted")
        self.assertEqual(sub.source_unavailable_reason({"usage": {"remaining": 0}}, now=now), "exhausted")
        # Expired via Unix timestamp or expires_on date string.
        self.assertEqual(sub.source_unavailable_reason({"usage": {"expire": now}}, now=now), "expired")
        self.assertEqual(sub.source_unavailable_reason({"usage": {"expire": now + 60}}, now=now), "")
        from datetime import date, timedelta
        today = date.fromtimestamp(now)
        self.assertEqual(sub.source_unavailable_reason({"usage": {"expires_on": today.isoformat()}}, now=now), "")
        self.assertEqual(sub.source_unavailable_reason({"usage": {"expires_on": (today - timedelta(days=1)).isoformat()}}, now=now), "expired")
        # Both exhausted and expired.
        self.assertEqual(
            sub.source_unavailable_reason({"usage": {"upload": 50, "download": 50, "total": 100, "expire": now - 10}}, now=now),
            "exhausted_expired",
        )

    def test_pool_auto_excludes_restores_preserves_aliases_and_falls_back(self):
        now = 1800000000
        def make_src(sid, label, node_names, usage, prefix=False, aliases=None):
            src = {
                "id": sid, "label": label, "prefix": prefix, "usage": usage,
                "nodes": [{"name": n, "type": "http", "server": "127.0.0.1", "port": 8080} for n in node_names],
            }
            if aliases is not None:
                src["aliases"] = dict(aliases)
            return src

        src_a = make_src("a", "机场A", ["SG-01", "JP-01"], {"upload": 60, "download": 40, "total": 100, "expire": 0},
                         prefix=False, aliases={"SG-01": "SG-01", "JP-01": "JP-01"})
        src_b = make_src("b", "机场B", ["SG-01", "US-01"], {"upload": 10, "download": 10, "total": 100, "expire": 0},
                         prefix=True)
        doc = sub.pool("pool-1", [src_a, src_b], now=now)
        # Source A is exhausted and excluded; Source B stays active and does not steal A's aliases.
        self.assertEqual(doc["excluded"], {"a": "exhausted"})
        self.assertEqual(doc["all_unavailable"], {})
        self.assertEqual([n["name"] for n in doc["nodes"]], ["【机场B】SG-01", "【机场B】US-01"])
        self.assertEqual(src_a["aliases"], {"SG-01": "SG-01", "JP-01": "JP-01"})
        self.assertIn("流量已用尽", sub.source_status_note(doc, src_a))
        self.assertEqual(sub.source_status_note(doc, src_b), "")

        # Once Source A has quota again, its nodes re-enter with identical original aliases.
        src_a["usage"] = {"upload": 0, "download": 0, "total": 100, "expire": 0}
        restored = sub.pool("pool-1", [src_a, src_b], now=now)
        self.assertEqual(restored["excluded"], {})
        self.assertEqual([n["name"] for n in restored["nodes"]], ["SG-01", "JP-01", "【机场B】SG-01", "【机场B】US-01"])

        # When ALL sources are unavailable, keep all nodes so the proxy core never empties out.
        src_a["usage"] = {"upload": 100, "download": 0, "total": 100}
        src_b["usage"] = {"expire": now - 10}
        fallback = sub.pool("pool-1", [src_a, src_b], now=now)
        self.assertEqual(fallback["excluded"], {})
        self.assertEqual(fallback["all_unavailable"], {"a": "exhausted", "b": "expired"})
        self.assertEqual(len(fallback["nodes"]), 4)
        self.assertIn("暂保留线路", sub.source_status_note(fallback, src_a))
        self.assertIn("订阅已到期", sub.source_status_note(fallback, src_b))

    def test_manual_refresh_immediately_excludes_and_restores_without_node_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "ferry"
            with patch.dict(os.environ, XDG_STATE_HOME=tmp, LOCALAPPDATA=tmp, APPDATA=tmp), \
                    patch.object(route_tool, "STATE", state_root), \
                    patch.object(sub, "apply_pool", side_effect=lambda old, doc: (sub.save(doc), doc)[1]) as apply_mock, \
                    patch.object(sub, "check_file"), \
                    patch.object(route_tool, "start_worker") as wake:
                sub.write_private("power.json", {"enabled": True})
                nodes_a = [{"name": "A1", "type": "http", "server": "127.0.0.1", "port": 8081}]
                nodes_b = [{"name": "B1", "type": "http", "server": "127.0.0.1", "port": 8082}]
                initial = sub.pool("p1", [
                    {"id": "sa", "label": "主订阅", "url": "https://a.invalid/sub", "nodes": nodes_a,
                     "skipped": 0, "updated": time.time(), "attempt": 0, "prefix": False,
                     "usage": {"upload": 10, "download": 10, "total": 100, "expire": 0}},
                    {"id": "sb", "label": "备用订阅", "url": "https://b.invalid/sub", "nodes": nodes_b,
                     "skipped": 0, "updated": time.time(), "attempt": 0, "prefix": True,
                     "usage": {"upload": 10, "download": 10, "total": 100, "expire": 0}},
                ])
                sub.save(initial)

                def fake_download(url, *, usage=None):
                    if url == "https://a.invalid/sub":
                        usage.update(usage_a)
                        return list(nodes_a), 0
                    usage.update({"upload": 10, "download": 10, "total": 100, "expire": 0})
                    return list(nodes_b), 0

                # 1) Refresh reports Source A exhausted (same raw nodes!) -> immediately excluded & rescanned.
                usage_a = {"upload": 50, "download": 50, "total": 100, "expire": 0}
                with patch.object(sub, "download", side_effect=fake_download):
                    msg = route_tool.change_source("refresh", label="主订阅")
                self.assertIn("已自动暂停：主订阅", msg)
                self.assertEqual([n["name"] for n in sub.load()["nodes"]], ["【备用订阅】B1"])
                self.assertEqual(apply_mock.call_count, 1)
                self.assertEqual(wake.call_count, 1)

                # 2) User tops up Source A and refreshes (same raw nodes!) -> immediately restored & rescanned.
                usage_a = {"upload": 0, "download": 0, "total": 100, "expire": 0}
                with patch.object(sub, "download", side_effect=fake_download):
                    msg = route_tool.change_source("refresh", label="主订阅")
                self.assertIn("已恢复纳入：主订阅", msg)
                self.assertEqual([n["name"] for n in sub.load()["nodes"]], ["A1", "【备用订阅】B1"])
                self.assertEqual(apply_mock.call_count, 2)
                self.assertEqual(wake.call_count, 2)

    def test_jms_url_auto_normalizes_to_clash_format(self):
        import subscription_parser as sp
        base = "https://jmssub.net/members/getsub.php?service=12345&id=abc-def"
        self.assertEqual(sp.normalize_jms_url(base), base + "&format=clash")
        self.assertEqual(sp.normalize_jms_url(base + "&format=clash"), base + "&format=clash")
        self.assertEqual(
            sp.normalize_jms_url(base + "&usedomains=1"),
            base + "&usedomains=1&format=clash",
        )
        other = "https://example.com/members/getsub.php?service=12345&id=abc-def"
        self.assertEqual(sp.normalize_jms_url(other), other)

        seen_urls = []
        sample_yaml = b"proxies:\n  - {name: JMS-1, type: http, server: 198.51.100.1, port: 8080}\n"

        class FakeResp:
            headers = {}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self, n=-1):
                return sample_yaml

        def fake_open(req, timeout=15):
            seen_urls.append(req.full_url)
            return FakeResp()

        with patch.object(sp, "fetch_jms_usage", return_value={}):
            nodes, skipped = sp.download(base, usage={}, open_fn=fake_open)
        self.assertEqual(seen_urls, [base + "&format=clash"])
        self.assertEqual(len(nodes), 1)
        self.assertEqual(skipped, 0)

    def test_restore_groups_picks_healthy_fallback_and_closes_stale_on_eviction(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "ferry"
            with patch.dict(os.environ, XDG_STATE_HOME=tmp, LOCALAPPDATA=tmp, APPDATA=tmp), \
                    patch.object(route_tool, "STATE", state_root):
                doc = sub.pool("p-evict", [
                    {"id": "stale", "label": "失效缓存", "url": "https://a.invalid/sub",
                     "nodes": [{"name": "M1", "type": "http", "server": "198.51.100.1", "port": 8080}],
                     "skipped": 0, "updated": 1, "attempt": 100, "refresh_error": "更新失败", "prefix": False,
                     "usage": {"upload": 90, "download": 0, "total": 100, "expire": 0}},
                    {"id": "exhausted", "label": "已耗尽", "url": "https://b.invalid/sub",
                     "nodes": [{"name": "T1", "type": "http", "server": "198.51.100.2", "port": 8080}],
                     "skipped": 0, "updated": 1, "attempt": 0, "prefix": True,
                     "usage": {"upload": 100, "download": 0, "total": 100, "expire": 0}},
                    {"id": "healthy", "label": "Socks", "url": "https://c.invalid/sub",
                     "nodes": [
                         {"name": "C1", "type": "http", "server": "198.51.100.3", "port": 8080},
                         {"name": "C2", "type": "http", "server": "198.51.100.4", "port": 8080},
                     ],
                     "skipped": 0, "updated": 1, "attempt": 0, "prefix": True,
                     "usage": {"upload": 0, "download": 10, "total": 1000, "reset_day": 10}},
                ])
                sub.save(doc)
                storage.save_json(storage.scoped_file("report", "claude"), {
                    "preset": "claude",
                    "standby": "【Socks】C2",
                    "table": [{"name": "【Socks】C2", "ready": True, "samples": 4, "error": ""}],
                })
                all_nodes = ["M1", "【Socks】C1", "【Socks】C2"]
                web_tag = sub.desktop_routes.selector(doc["nodes"])
                runtime = {
                    "proxies": {
                        "AI-ROUTE": {"all": all_nodes, "now": "M1"},
                        "AI-ROUTE-CLAUDE": {"all": all_nodes, "now": "M1"},
                        "AI-ROUTE-GPT": {"all": all_nodes, "now": "【Socks】C1"},
                        web_tag: {"all": list(sub.GROUPS.values()), "now": "AI-ROUTE"},
                    }
                }
                puts = []
                closed = []
                with patch.object(sub, "api_get", return_value=runtime), \
                        patch.object(sub, "api_put", side_effect=lambda ep, body: puts.append((ep, body))), \
                        patch.object(sub, "close_stale_connections", side_effect=lambda g, t: closed.append((g, t))):
                    sub.restore_groups(doc, {
                        "AI-ROUTE": "【已耗尽】T1",
                        "AI-ROUTE-CLAUDE": "【已耗尽】T1",
                        "AI-ROUTE-GPT": "【Socks】C1",
                    })
                self.assertIn(("/proxies/AI-ROUTE", {"name": "【Socks】C1"}), puts)
                self.assertIn(("/proxies/AI-ROUTE-CLAUDE", {"name": "【Socks】C2"}), puts)
                self.assertNotIn("/proxies/AI-ROUTE-GPT", [ep for ep, _ in puts])
                self.assertEqual(closed, [("AI-ROUTE", "【Socks】C1"), ("AI-ROUTE-CLAUDE", "【Socks】C2")])

    def test_cleanup_old_update_dirs_removes_stale_keeps_active_and_unrelated(self):
        import win_updater
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "tmp_updates"
            old1 = base / "ferry-update-v0.4.18"
            old2 = base / "ferry-update-v0.4.20"
            active = base / "ferry-update-v0.4.22"
            other = base / "unrelated-dir"
            for d in (old1, old2, active, other):
                d.mkdir(parents=True)
                (d / "dummy.bin").write_bytes(b"data")
            removed = win_updater.cleanup_old_update_dirs(keep_dir=active, base_dir=base)
            self.assertEqual(removed, 2)
            self.assertFalse(old1.exists())
            self.assertFalse(old2.exists())
            self.assertTrue(active.exists())
            self.assertTrue(other.exists())

    def test_manual_source_toggle_excludes_preserves_aliases_and_guards_last_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "ferry"
            with patch.dict(os.environ, XDG_STATE_HOME=tmp, LOCALAPPDATA=tmp, APPDATA=tmp), \
                    patch.object(route_tool, "STATE", state_root), \
                    patch.object(sub, "apply_pool", side_effect=lambda old, doc: (sub.save(doc), doc)[1]) as apply_mock, \
                    patch.object(route_tool, "start_worker"):
                doc = sub.pool("p-toggle", [
                    {"id": "sub-a", "label": "主订阅", "url": "https://a.invalid/sub",
                     "nodes": [{"name": "A1", "type": "http", "server": "198.51.100.1", "port": 8080}],
                     "skipped": 0, "updated": 1, "attempt": 0, "prefix": False,
                     "usage": {"upload": 0, "download": 0, "total": 100, "expire": 0}},
                    {"id": "sub-b", "label": "备用订阅", "url": "https://b.invalid/sub",
                     "nodes": [{"name": "B1", "type": "http", "server": "198.51.100.2", "port": 8080}],
                     "skipped": 0, "updated": 1, "attempt": 0, "prefix": True,
                     "usage": {"upload": 0, "download": 0, "total": 100, "expire": 0}},
                ])
                sub.save(doc)
                sub.write_private("power.json", {"enabled": True})

                # 1) Disable 备用订阅 -> excluded from active pool, aliases preserved.
                msg = route_tool.change_source("disable", label="备用订阅")
                self.assertIn("已暂停「备用订阅」参与选线", msg)
                loaded = sub.load()
                self.assertEqual([n["name"] for n in loaded["nodes"]], ["A1"])
                self.assertEqual(loaded["excluded"], {"sub-b": "disabled"})
                src_b = next(s for s in loaded["sources"] if s["id"] == "sub-b")
                self.assertEqual(src_b["aliases"], {"B1": "【备用订阅】B1"})
                self.assertIn("已手动暂停", sub.source_status_note(loaded, src_b))
                self.assertEqual(apply_mock.call_count, 1)

                # 2) Auto background refresh (due_only=True) skips disabled subscription.
                seen = []
                def fake_download(url, *, usage=None):
                    seen.append(url)
                    return [{"name": "A1", "type": "http", "server": "198.51.100.1", "port": 8080}], 0
                with patch.object(sub, "download", side_effect=fake_download), \
                        patch.object(sub, "check_file"):
                    sub.prepare_refresh(loaded, due_only=True)
                self.assertEqual(seen, ["https://a.invalid/sub"])

                # 3) Cannot disable the sole remaining enabled subscription.
                with self.assertRaises(route_tool.control.ControlError) as ctx:
                    route_tool.change_source("disable", label="主订阅")
                self.assertIn("至少需要保留一份", str(ctx.exception))

                # 4) Re-enable 备用订阅 -> nodes restored with identical aliases.
                msg_on = route_tool.change_source("enable", label="备用订阅")
                self.assertIn("已启用「备用订阅」参与选线", msg_on)
                restored = sub.load()
                self.assertEqual([n["name"] for n in restored["nodes"]], ["A1", "【备用订阅】B1"])
                self.assertEqual(restored["excluded"], {})

                # 5) Disable 备用订阅 then remove 主订阅 -> 备用订阅 auto re-enabled so pool stays active.
                route_tool.change_source("disable", label="备用订阅")
                route_tool.change_source("remove", label="主订阅")
                survivor = sub.load()
                self.assertEqual(len(survivor["sources"]), 1)
                self.assertTrue(sub.source_enabled(survivor["sources"][0]))
                self.assertEqual([n["name"] for n in survivor["nodes"]], ["【备用订阅】B1"])

    def test_decoupled_general_traffic_plan_low_cost_and_paused_source(self):
        import desktop_routes
        import singbox
        self.assertEqual(
            desktop_routes.low_cost_nodes(["台湾 x2.0", "美国专线", "香港 x0.1", "日本 x0.5"]),
            ["香港 x0.1", "日本 x0.5"],
        )
        self.assertEqual(
            desktop_routes.low_cost_nodes(["台湾 x2.0", "美国专线", "日本 x1.5"]),
            ["美国专线"],
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp) / "ferry"
            with patch.dict(os.environ, XDG_STATE_HOME=tmp, LOCALAPPDATA=tmp, APPDATA=tmp), \
                    patch.object(route_tool, "STATE", state_root):
                doc = sub.pool("p-web", [
                    {"id": "sub-ai", "label": "AI专线", "url": "https://a.invalid/sub",
                     "nodes": [
                         {"name": "香港 x0.1", "type": "http", "server": "198.51.100.1", "port": 8080},
                         {"name": "美国专线", "type": "http", "server": "198.51.100.2", "port": 8080},
                         {"name": "台湾 x2.0", "type": "http", "server": "198.51.100.3", "port": 8080},
                     ],
                     "skipped": 0, "updated": 1, "attempt": 0, "prefix": False,
                     "usage": {"upload": 0, "download": 0, "total": 100, "expire": 0}},
                    {"id": "sub-socks", "label": "Socks", "url": "https://b.invalid/sub",
                     "nodes": [
                         {"name": "S1", "type": "http", "server": "198.51.100.4", "port": 8080},
                     ],
                     "skipped": 0, "updated": 1, "attempt": 0, "prefix": True, "enabled": False,
                     "usage": {"upload": 0, "download": 10, "total": 1000, "reset_day": 10}},
                ])
                sub.save(doc)
                self.assertEqual([n["name"] for n in doc["nodes"]], ["香港 x0.1", "美国专线", "台湾 x2.0"])
                self.assertEqual([n["name"] for n in doc["extra_web_nodes"]], ["【Socks】S1"])
                sub.write_private("follow.json", {"preset": "source:sub-socks"})
                self.assertIn("当前正用于普通非大陆流量", sub.source_status_note(doc, doc["sources"][1]))

                cfg = sub.config(doc, uplink={"interface": "eth0", "dns": ["1.1.1.1"]})
                groups = {g["name"]: g for g in cfg["proxy-groups"]}
                # AI groups strictly exclude manually paused Socks nodes.
                self.assertNotIn("【Socks】S1", groups["AI-ROUTE"]["proxies"])
                # Dedicated web groups include low_cost (0.1x only!) and paused Socks source.
                self.assertEqual(groups["AI-ROUTE-WEB-LOW"]["proxies"], ["香港 x0.1"])
                self.assertEqual(groups["AI-ROUTE-WEB-SRC-sub-socks"]["proxies"], ["【Socks】S1"])
                self.assertEqual(groups["AI-ROUTE-WEB"]["proxies"][0], "AI-ROUTE-WEB-SRC-sub-socks")

                sb_cfg = singbox.service(
                    doc["nodes"], "eth0", 8899, sub.GROUPS, sub.SERVICE_DOMAINS,
                    {"name": "sing-box", "port": 19090, "secret": "tok"},
                    Path(tmp), ["1.1.1.1"], follow="source:sub-socks", doc=doc,
                )
                outs = {o["tag"]: o for o in sb_cfg["outbounds"]}
                self.assertNotIn("【Socks】S1", outs["AI-ROUTE"]["outbounds"])
                self.assertEqual(outs["AI-ROUTE-WEB-LOW"]["outbounds"], ["香港 x0.1"])
                self.assertEqual(outs["AI-ROUTE-WEB-SRC-sub-socks"]["outbounds"], ["【Socks】S1"])
                self.assertEqual(outs["AI-ROUTE-WEB"]["default"], "AI-ROUTE-WEB-SRC-sub-socks")

                # Exhausted paused source is excluded from extra_web_nodes and falls back safely.
                exhausted_doc = sub.pool("p-web", [
                    doc["sources"][0],
                    {**doc["sources"][1], "usage": {"upload": 1000, "download": 0, "total": 1000}},
                ])
                self.assertEqual(exhausted_doc["extra_web_nodes"], [])
                plan = sub.web_plan_for(exhausted_doc, "mihomo", follow="source:sub-socks")
                self.assertEqual(plan["target"], "AI-ROUTE")


if __name__ == "__main__":
    unittest.main()
