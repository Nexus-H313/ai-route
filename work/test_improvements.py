"""Regression tests for parser safety, download fallback, uplink adaptation, slot naming and packaging."""
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import yaml

SRC = Path(__file__).resolve().parents[1] / "outputs/ferry"
sys.path.insert(0, str(SRC))

import control
import probe
import ranking
import route_tool
import singbox
import subscription as sub
import subscription_parser
import targets


class SimpleHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        payload = self.server.payload
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class ImprovementsTest(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(
            os.environ,
            XDG_STATE_HOME=self.temp,
            XDG_RUNTIME_DIR=self.temp,
            LOCALAPPDATA=self.temp,
            APPDATA=self.temp,
        ))
        self.stack.enter_context(patch.object(route_tool, "STATE", Path(self.temp) / "ferry"))

    def test_safe_options_allows_shared_yaml_anchor_dag_and_rejects_cycles(self):
        raw = b"""
proxies:
  - name: SharedAnchor
    type: vmess
    server: 198.51.100.10
    port: 443
    uuid: 11111111-1111-1111-1111-111111111111
    alterId: 0
    cipher: auto
    network: ws
    alpn: &shared_list [h2, http/1.1]
    ws-opts:
      path: /ws
      headers:
        Host: example.test
        X-Copy: *shared_list
"""
        nodes, skipped = sub.parse(raw)
        self.assertEqual(skipped, 0)
        self.assertEqual([n["name"] for n in nodes], ["SharedAnchor"])

        cyclic = {"name": "Loop"}
        cyclic["self"] = cyclic
        self.assertFalse(sub.safe_options(cyclic, set()))

    def test_probe_batches_isolates_singbox_unsupported_nodes(self):
        nodes = {
            "Good": {"name": "Good", "type": "http", "server": "198.51.100.1", "port": 8080},
            "Bad": {"name": "Bad", "type": "anytls", "server": "198.51.100.2", "port": 443},
        }
        addresses = {"198.51.100.1": "198.51.100.1", "198.51.100.2": "198.51.100.2"}
        measured = []
        rejected = {}

        @contextlib.contextmanager
        def fake_listeners(batch, addrs, iface, binary):
            singbox.probes(batch, addrs, {n: 10000 + i for i, n in enumerate(batch)}, "tok", iface)
            yield ({n: 10000 + i for i, n in enumerate(batch)}, "tok", 12345)

        with patch.object(probe, "_listeners", side_effect=fake_listeners):
            probe._batches(nodes, addresses, "lo", "/tmp/sing-box",
                           lambda listeners: measured.extend(listeners.keys()),
                           lambda name, reason: rejected.__setitem__(name, reason))
        self.assertEqual(measured, ["Good"])
        self.assertEqual(rejected, {"Bad": "unsupported-node-config"})

    def test_download_falls_back_to_direct_when_env_proxy_fails(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SimpleHandler)
        self.stack.callback(server.server_close)
        server.payload = yaml.safe_dump({"proxies": [
            {"name": "DirectOK", "type": "http", "server": "198.51.100.5", "port": 8080}
        ]}).encode()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.stack.callback(server.shutdown)

        url = f"http://127.0.0.1:{server.server_port}/sub"
        # Point HTTP proxy to an unreachable closed port; direct fallback should succeed.
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            dead_port = closed.getsockname()[1]
        with patch.dict(os.environ, {
                "http_proxy": f"http://127.0.0.1:{dead_port}",
                "HTTP_PROXY": f"http://127.0.0.1:{dead_port}",
                "all_proxy": "", "ALL_PROXY": "", "no_proxy": "", "NO_PROXY": ""}, clear=False):
            nodes, skipped = sub.download(url)
        self.assertEqual(skipped, 0)
        self.assertEqual([n["name"] for n in nodes], ["DirectOK"])

    def test_download_falls_back_to_local_proxy_when_direct_fails(self):
        payload = yaml.safe_dump({"proxies": [
            {"name": "ProxyOK", "type": "http", "server": "198.51.100.6", "port": 8080}
        ]}).encode()

        class FakeResponse(io.BytesIO):
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        class FakeOpener:
            def __init__(self, handler):
                self.proxies = handler.proxies

            def open(self, req, timeout=15):
                return FakeResponse(payload)

        sub.write_private("power.json", {"enabled": True})
        with patch.object(sub, "enabled", return_value=True), patch.object(
                sub, "proxy_port", return_value=8899), patch.object(
                sub, "urlopen", side_effect=URLError("blocked")), patch.dict(
                os.environ, {"http_proxy": "", "https_proxy": "", "all_proxy": "",
                             "HTTP_PROXY": "", "HTTPS_PROXY": "", "ALL_PROXY": ""}, clear=False), patch.object(
                subscription_parser, "build_opener", side_effect=FakeOpener) as build:
            nodes, _ = sub.download("https://provider.example/sub")
        self.assertEqual([n["name"] for n in nodes], ["ProxyOK"])
        handler = build.call_args.args[0]
        self.assertEqual(handler.proxies["https"], "http://127.0.0.1:8899")

    def test_download_does_not_retry_on_http_403(self):
        err = HTTPError("https://provider.example/sub", 403, "Forbidden", {}, io.BytesIO(b"denied"))
        with patch.object(sub, "urlopen", side_effect=err), patch.object(
                subscription_parser, "_fallback_opener") as fallback:
            with self.assertRaises(control.ControlError):
                sub.download("https://provider.example/sub")
        fallback.assert_not_called()

    def test_uplink_falls_back_to_ipv6_default_route_and_dns(self):
        def fake_ip(cmd, **kwargs):
            if "-4" in cmd:
                return b"[]"
            return json.dumps([{"dev": "eth0", "metric": 100, "flags": []}]).encode()

        with patch.object(control.subprocess, "check_output", side_effect=fake_ip):
            self.assertEqual(control._uplink({}), "eth0")

        with patch.object(sub.subprocess, "check_output",
                          return_value="Link 2 (eth0): 2001:4860:4860::8888 fe80::1%eth0"):
            self.assertEqual(sub.dns_servers("eth0"), ["2001:4860:4860::8888"])
        self.assertEqual(sub._mihomo_nameserver("2001:4860:4860::8888", "eth0"), "[2001:4860:4860::8888]#eth0")

    def test_reconcile_uplink_reloads_when_interface_changes(self):
        doc = sub.pool("sub-1", [{
            "id": "sub-1", "label": "我的", "url": "https://example.test/sub",
            "nodes": [{"name": "A", "type": "http", "server": "198.51.100.1", "port": 8080}],
            "skipped": 0, "updated": 1, "attempt": 0, "prefix": False,
        }])
        sub.save(doc)
        sub.write_private("power.json", {"enabled": True})
        sub.write_private(sub.UPLINK_FILE, {"interface": "wlan0", "dns": ["192.168.1.1"]})
        new_uplink = {"interface": "eth0", "dns": ["10.0.0.1"]}
        with patch.object(sub, "current_uplink", return_value=new_uplink), patch.object(
                sub, "group_choices", return_value={"AI-ROUTE": "A"}), patch.object(
                sub, "check_file") as check, patch.object(
                sub, "api_put") as put, patch.object(
                sub, "wait_ready") as ready, patch.object(
                sub, "restore_groups") as restore:
            changed = sub.reconcile_uplink()
        self.assertTrue(changed)
        check.assert_called_once()
        put.assert_called_once()
        self.assertEqual(put.call_args.args[0], "/configs?force=true")
        ready.assert_called_once()
        restore.assert_called_once()
        self.assertEqual(sub.saved_uplink(), new_uplink)

    def test_ranking_accepts_canonical_and_legacy_endpoint_slots(self):
        now = 1_700_000_000
        history = {
            "canonical": [
                {"ts": now - 120, "primary": 0.4, "secondary": 0.5},
                {"ts": now - 60, "primary": 0.3, "secondary": 0.6},
                {"ts": now, "primary": 0.35, "secondary": 0.45},
            ],
            "legacy": [
                {"ts": now - 120, "gemini": 0.4, "antigravity": 0.5},
                {"ts": now - 60, "gemini": 0.3, "antigravity": 0.6},
                {"ts": now, "gemini": 0.35, "antigravity": 0.45},
            ],
        }
        stats = ranking.assess(history, ["canonical", "legacy"], now)
        self.assertTrue(stats["canonical"].ready)
        self.assertEqual(stats["canonical"].primary_p90, stats["legacy"].primary_p90)
        self.assertEqual(stats["canonical"].secondary_p90, stats["legacy"].secondary_p90)
        self.assertEqual(stats["canonical"].gemini_p90, stats["canonical"].primary_p90)
        self.assertEqual(stats["canonical"].antigravity_rate, stats["canonical"].secondary_rate)
        self.assertEqual(targets.slot_values({"primary": 1.0, "secondary": 2.0}), (1.0, 2.0))
        self.assertEqual(targets.slot_values({"gemini": 1.0, "antigravity": 2.0}), (1.0, 2.0))

    def test_manual_hold_is_overridden_and_cleared_on_outage(self):
        now = time.time()
        nodes = {
            "manual-dead": {"name": "manual-dead", "type": "http", "server": "198.51.100.1", "port": 8080},
            "standby-ok": {"name": "standby-ok", "type": "http", "server": "198.51.100.2", "port": 8080},
        }
        inv = control.RouteInventory("AI-ROUTE-GPT", "manual-dead", nodes, {}, "eth0", "profile-1", "", "openai", (), None, ())
        context = route_tool.digest((inv.profile_id, inv.group, inv.uplink))
        sigs = {n: route_tool.digest(cfg) for n, cfg in nodes.items()}
        seed_state = {
            "context": context,
            "history": {
                "manual-dead": [{"ts": now - 120, "gemini": 0.4, "antigravity": 0.4}],
                "standby-ok": [
                    {"ts": now - 180, "gemini": 0.4, "antigravity": 0.3},
                    {"ts": now - 120, "gemini": 0.4, "antigravity": 0.3},
                    {"ts": now - 60, "gemini": 0.4, "antigravity": 0.3},
                ],
            },
            "signatures": sigs,
            "last_seen": "manual-dead",
            "last_switch": now - 300,
            "manual_until": now + 3000,
            "last_full": now - 60,
            "last_change": {"ts": now - 300, "old": "standby-ok", "new": "manual-dead", "by": "手动选择"},
        }
        route_tool.save_json("schedule.json", {"enabled": True})
        route_tool.save_json(route_tool.scoped_file("state", "openai"), seed_state)
        route_tool.save_json("switch-policy.json", {
            context: {k: seed_state[k] for k in ("last_seen", "last_change", "manual_until", "last_switch")}
        })
        switches = []

        def fake_measure(batch, *, on_result=None, rounds=1, preset="openai", **kwargs):
            for _ in range(rounds):
                for name in batch:
                    ok = name == "standby-ok"
                    metric = {"ok": ok, "seconds": 0.35 if ok else 0.0, "status": 200 if ok else 0, "error": "" if ok else "timeout"}
                    on_result({"node": name, "preset": preset, "gemini": metric, "antigravity": metric})
            return []

        with patch.object(control, "discover", return_value=inv), patch.object(
                control, "current_choice", return_value="manual-dead"), patch.object(
                control, "switch", side_effect=lambda _inv, tgt: switches.append(tgt)), patch.object(
                route_tool.probe, "measure", side_effect=fake_measure):
            route_tool.scan_target("openai", None, False, False, quick=True)

        self.assertEqual(switches, ["standby-ok"])
        report = route_tool.read_report("openai")
        self.assertEqual(report["current"], "standby-ok")
        self.assertEqual(report["manual_until"], 0)
        self.assertIn("优先保障可用", report["reason"])

    def test_install_script_lists_all_python_modules(self):
        script = (SRC / "install.sh").read_text(encoding="utf-8")
        match = re.search(r"for module in ([^;]+);", script)
        self.assertIsNotNone(match)
        installed = set(match.group(1).split())
        actual = {p.name for p in SRC.glob("*.py")}
        self.assertEqual(actual - installed, set(), f"install.sh missing modules: {actual - installed}")
        self.assertEqual(installed - actual, set(), f"install.sh lists nonexistent modules: {installed - actual}")


if __name__ == "__main__":
    unittest.main()
