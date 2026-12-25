"""Exercise subscription download, real core start/reload and selector isolation locally."""
import base64
import contextlib
import functools
import shutil
import http.server
import os
import json
import time
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import yaml

SRC = Path(__file__).resolve().parents[1] / "outputs/ferry"
sys.path.insert(0, str(SRC))
import control
import pool_faults
import route_tool
import subscription as sub


# PNG encoding https://example.invalid/subscription for local decoder tests.
QR_IMAGE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAASgAAAEoAQAAAADDfFG0AAABdUlEQVR42u2ZwW7DMAxD+Yb9/y9zB0lO2z"
    "jGjhvAHtLU4OlBkikW6xefL0UVVVRR/TXVtyRR78YYGQvJcxpen7zkomaEJAv5Og2vGy8heZ7CFl6n4XVS"
    "ISwIiWN9aWYV1ZgivE68vHAZXxdAeO15NR/cd6TpSzK8PseVP342J6cfn1UAEprH1BwQP7H3X1AG1UyNma"
    "vKwuutHxnzRcPz5S4cXlt/j8xVUW0pxriG166+TO+Qq8CIv9/yslQzq6mtriT79kZlgYW7wNxbZPzXk5+Q"
    "JQwFjF6MjJx5v1WVi/ByEdivXiy83vsRecZ8jbJ5J7x2/diVtQJCkCXj3I/7eS+B1Y7VZfOzb5/yiRrzy3"
    "i5t8nwOuQTY0/bj4kpvvC65RPAilc7nZDiJx73x/byXP3oujpTX3de65+h+lqZtHHq61nVnVjhoSucSF54"
    "VFU+MU3p+NV9P/rtxrwMWMMLr5v/eglxJppw/OrZf2UyRRVVVP9I9QOOGqhyjB+eOgAAAABJRU5ErkJggg"
    "=="
)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_CONNECT(self):
        self.send_response(200)
        self.end_headers()
        self.handle_one_request()

    def do_GET(self):
        if self.path.endswith("/long-stream"):
            self.send_response(200)
            self.send_header("Content-Length","6")
            self.end_headers()
            self.wfile.write(b"one")
            self.wfile.flush()
            self.server.stream_release.wait(8)
            self.wfile.write(b"two")
            return
        payload = getattr(self.server, "responses", {}).get(self.path, self.server.payload)
        self.send_response(200)
        if getattr(self.server, "fixture_html", False):
            self.send_header("Content-Type", "text/html")
        if userinfo := getattr(self.server, "subscription_info", {}).get(self.path):
            self.send_header("subscription-userinfo", userinfo)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class SubscriptionTest(unittest.TestCase):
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
        self.stack.enter_context(patch.object(route_tool, "STATE", Path(self.temp)/"ferry"))
        # These tests exercise an explicitly enabled proxy and its live cores.
        sub.write_private("power.json", {"enabled": True})
        self.start = self.stack.enter_context(patch.object(route_tool, "start_worker"))
        self.stack.enter_context(patch.object(control, "_uplink", return_value="lo"))
        self.proc = None
        self.stack.callback(self.stop)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.stack.enter_context(patch.object(sub, "DEFAULT_PORT", free.getsockname()[1]))
        self.stack.enter_context(patch.object(sub, "systemctl", side_effect=self.unit))
        self.listener = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.stack.callback(self.listener.server_close)
        threading.Thread(target=self.listener.serve_forever, daemon=True).start()
        self.stack.callback(self.listener.shutdown)
        self.url = f"http://127.0.0.1:{self.listener.server_port}/profile?token=local-test"
        self.set_nodes("A", "B")

    def set_nodes(self, *names):
        self.listener.payload = yaml.safe_dump({"proxies":[
            dict(name=name, type="http", server="127.0.0.1", port=self.listener.server_port)
            for name in names], "external-controller":"0.0.0.0:1337"}).encode()

    def unit(self, *args):
        if args[0] in ("disable","restart"):
            self.stop()
        if args[0] != "disable" and self.proc is None:
            self.proc = subprocess.Popen([sys.executable,"-c",
                f"import subscription as s; s.control._uplink=lambda _: 'lo'; s.DEFAULT_PORT={sub.DEFAULT_PORT}; s.serve()"],
                cwd=SRC, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(timeout=5)
            self.proc = None

    def test_without_verge_or_system_core(self):
        # A clean XDG data tree and a PATH containing only OS tools.
        bindir = Path(self.temp) / "bin"
        bindir.mkdir()
        for name in ("ip", "curl", "resolvectl", "ss"):
            if executable := shutil.which(name):
                (bindir / name).symlink_to(executable)
        with patch.dict(os.environ, PATH=str(bindir), XDG_DATA_HOME=self.temp), patch.object(
                control, "_controller", side_effect=AssertionError("unexpected Verge access")):
            self.assertFalse(control.verge_configured())
            route_tool.change_source("import", self.url)
            self.assertEqual(Path(f"/proc/{self.proc.pid}/exe").resolve(),
                             (SRC/"runtime/mihomo").resolve())
            inv = control.discover()
            control.switch(inv, "B")
            self.assertEqual(control.current_choice(inv), "B")
            # Both imported nodes point to our local HTTP proxy fixture. Serve
            # its response via the actual independent mixed port without WAN.
            get = subprocess.run(["curl", "-qsS", "--noproxy", "", "-x", f"http://127.0.0.1:{sub.proxy_port()}",
                                  "--fail", "--max-time", "5", "http://192.0.2.1/test"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.assertEqual(get.returncode, 0)
            self.assertEqual(get.stdout, self.listener.payload)

    def test_manual_power_import_stop_and_resume_with_real_core(self):
        import system_proxy
        desktop = system_proxy.Desktop(system_proxy.Gio.memory_settings_backend_new())
        self.stack.enter_context(patch.object(system_proxy, "Desktop", return_value=desktop))
        power = route_tool.power
        (sub.directory() / "power.json").unlink()
        with patch.object(power, "units") as units, patch.dict(os.environ, XDG_CURRENT_DESKTOP="GNOME"), patch.object(
                system_proxy, "claim", wraps=system_proxy.claim) as takeover:
            route_tool.change_source("import", self.url)
            self.assertTrue(sub.stopped())
            self.assertIsNone(self.proc)
            self.start.assert_not_called()
            takeover.assert_not_called()
            units.assert_not_called()
            before = sub.load()["id"]
            power.set_running(True)
            sub.desktop_ready()
            self.assertIsNotNone(self.proc)
            takeover.assert_called_once()
            power.set_running(False)
            self.assertIsNone(self.proc)
            self.assertTrue(sub.stopped())
            self.assertFalse(system_proxy.backup())
            self.assertEqual(sub.load()["id"], before)
            self.assertFalse((route_tool.STATE / "request-full").exists())
            units.reset_mock()
            self.start.reset_mock()
            self.set_nodes("A", "C")
            route_tool.change_source("refresh")
            self.assertEqual([n["name"] for n in sub.load()["nodes"]], ["A", "C"])
            self.assertFalse(route_tool.run_scan(scheduled=True))
            route_tool.set_scheduled(False)
            self.start.assert_not_called()
            units.assert_not_called()
            self.assertIsNone(self.proc)
            power.set_running(True)
            sub.desktop_ready()
            self.assertFalse(route_tool.scheduled_enabled())
            self.assertEqual(sub.load()["id"], before)
            self.assertEqual(system_proxy.status(), "on")
            power.set_running(False)

    def test_start_and_stop_recover_from_stale_preference_and_failed_cleanup(self):
        import system_proxy
        power = route_tool.power
        sub.write_private("power.json", {"enabled": False})
        route_tool.change_source("import", self.url)
        sub.write_private("power.json", {"enabled": True})
        with patch.object(power, "units"), patch.object(system_proxy, "claim"), patch.object(
                power, "runtime_state", side_effect=lambda _: "running" if self.proc else "stopped"), patch.object(
                system_proxy, "direct", side_effect=[control.ControlError("清理失败"), "", ""]):
            power.set_running(True)
            sub.wait_ready()
            pid = self.proc.pid
            power.set_running(True)
            self.assertEqual(self.proc.pid, pid)
            with self.assertRaisesRegex(control.ControlError, "清理失败"):
                power.set_running(False)
            self.assertIsNone(self.proc)
            self.assertTrue(sub.stopped())
            self.assertFalse((route_tool.STATE / "request-full").exists())
            power.set_running(False)
            self.assertIsNone(self.proc)
            power.set_running(True)
            sub.wait_ready()
            self.assertFalse(sub.stopped())
            power.set_running(False)

    def test_failed_start_rolls_back_and_can_immediately_retry(self):
        import system_proxy
        power = route_tool.power
        sub.write_private("power.json", {"enabled": False})
        route_tool.change_source("import", self.url)
        with patch.object(power, "units") as units, patch.object(power, "runtime_state", return_value="failed"), patch.object(
                system_proxy, "claim"), patch.object(system_proxy, "direct", side_effect=control.ControlError("清理失败")):
            with patch.object(sub, "wait_ready", side_effect=control.ControlError("启动失败")):
                with self.assertRaisesRegex(control.ControlError, "启动失败") as error:
                    power.set_running(True)
            self.assertIn("清理失败", str(error.exception))
            self.assertTrue(sub.stopped())
            self.assertIsNone(self.proc)
            units.assert_any_call("reset-failed", sub.UNIT)
            power.set_running(True)
            sub.wait_ready()
            self.assertFalse(sub.stopped())

    def test_runtime_state_uses_unit_readiness_and_core_pid(self):
        from types import SimpleNamespace
        power = route_tool.power
        for unit, active, substate, pid, expected in (
                (sub.UNIT, "active", "running", "91", "running"),
                (sub.UNIT, "active", "exited", "0", "unknown"),
                (sub.UNIT, "activating", "start-post", "91", "starting"),
                (sub.UNIT, "activating", "auto-restart", "0", "restarting"),
                (sub.UNIT, "deactivating", "stop", "91", "stopping"),
                (sub.UNIT, "failed", "failed", "0", "failed"),
                (sub.UNIT, "inactive", "dead", "0", "stopped"),
                (power.PATH_UNIT, "active", "waiting", "0", "running")):
            with self.subTest(active=active, substate=substate), patch.object(subprocess, "run", return_value=SimpleNamespace(
                    stdout=f"LoadState=loaded\nActiveState={active}\nSubState={substate}\nMainPID={pid}\n")):
                self.assertEqual(power.runtime_state(unit), expected)
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("systemctl", 3)):
            self.assertEqual(power.runtime_state(sub.UNIT), "unknown")

    def test_occupied_preferred_port_is_skipped_and_choice_survives_restart(self):
        preferred = sub.DEFAULT_PORT
        self.assertEqual(sub.proxy_port(), preferred)
        with socket.socket() as foreign:
            foreign.bind(("127.0.0.1", preferred))
            foreign.listen()
            route_tool.change_source("import", self.url)
            selected = sub.proxy_port()
            self.assertNotEqual(selected, preferred)
            sub.confirm_listener(self.proc.pid)
            sub.desktop_ready()
            self.assertEqual(sub.api_get("/configs")["mixed-port"], selected)
        self.unit("restart")
        sub.wait_ready()
        sub.confirm_listener(self.proc.pid)
        self.assertEqual(sub.proxy_port(), selected)
        self.stop()
        with socket.socket(type=socket.SOCK_DGRAM) as foreign_udp:
            foreign_udp.bind(("127.0.0.1", selected))
            self.unit("restart")
            sub.wait_ready()
            self.assertEqual(sub.proxy_port(), preferred)
            sub.confirm_listener(self.proc.pid)

    def test_legacy_disk_state_displays_old_port_until_core_upgrades(self):
        route_tool.change_source("import", self.url)
        self.stop()
        (sub.directory()/"port.json").unlink()
        self.assertEqual(sub.proxy_port(), 17893)
        self.unit("restart")
        sub.wait_ready()
        self.assertEqual(sub.proxy_port(), sub.DEFAULT_PORT)
        sub.confirm_listener(self.proc.pid)

    def test_startup_check_follows_port_published_by_core(self):
        route_tool.change_source("import", self.url)
        selected = sub.proxy_port()
        with patch.object(sub, "proxy_port", side_effect=[sub.LEGACY_PORT, selected]):
            sub.confirm_listener(self.proc.pid)

    def add_two(self):
        self.other = http.server.ThreadingHTTPServer(("127.0.0.2", 0), Handler)
        self.other.payload = b"backup-path"
        threading.Thread(target=self.other.serve_forever, daemon=True).start()
        self.addCleanup(self.other.server_close)
        self.addCleanup(self.other.shutdown)
        def feed(host, port, names):
            return yaml.safe_dump({"proxies":[dict(name=n,type="http",server=host,port=port)
                                               for n in names]}).encode()
        self.feed = feed
        self.two = self.url.replace("/profile?", "/second?")
        self.listener.responses = {
            "/profile?token=local-test": feed("127.0.0.1", self.listener.server_port, ["A", "B"]),
            "/second?token=local-test": feed("127.0.0.2", self.other.server_port, ["A"])}
        self.listener.payload = b"primary-path"
        route_tool.change_source("import", self.url, "我的")
        route_tool.change_source("import", self.two, "同事")
        return sub.load()

    def test_import_current_clash_source_without_echoing_url(self):
        root = Path(self.temp)/"verge"
        root.mkdir()
        (root/"profiles.yaml").write_text(yaml.safe_dump({"current":"me","items":[
            {"uid":"other","type":"remote","url":"https://example.invalid/other"},
            {"uid":"me","type":"remote","url":self.url}]}))
        with patch.object(control,"_data_dir",return_value=root):
            message=route_tool.change_source("import-clash",label="我的")
        self.assertNotIn("local-test",message)
        self.assertEqual(sub.load()["sources"][0]["url"],self.url)
        self.assertEqual(len(control.discover().nodes),2)

    def test_legacy_vmess_ws_fields_survive_native_validation(self):
        base = dict(name="legacy", type="vmess", network="ws", server="192.0.2.3", port=443,
                    uuid="00000000-0000-4000-8000-000000000001", cipher="auto", alterId=0)
        old = {**base, "ws-path":"/edge", "ws-headers":{"Host":"example.org"}}
        raw = yaml.safe_dump({"proxies":[old,{**old, "name":"new", "ws-opts":{"path":"/canonical"}}]})
        nodes, skipped = sub.parse(raw.encode())
        self.assertEqual(skipped,0)
        self.assertEqual(nodes[0]["ws-opts"],{"path":"/edge","headers":{"Host":"example.org"}})
        self.assertEqual(nodes[1]["ws-opts"]["path"],"/canonical")
        self.assertNotIn("ws-path",nodes[0])
        with sub.rendered_file({"nodes":nodes}) as f:
            sub.check_file(f.name)
        self.assertEqual(sub.normalize_websocket({**base,"ws-path":123})["ws-path"],123)

    def test_import_complete_nodes_before_broken_rules_and_keep_cache_on_broken_nodes(self):
        header = "endpoint: &base {type: http, server: 127.0.0.1, port: 8080}\nproxies:\n"
        item = "- {<<: *base, name: 测试}\n"
        path = Path(self.temp) / "provider.yaml"
        path.write_text(header + item + "rules:\n- 'unterminated")
        route_tool.change_source("import-file", str(path))
        self.assertEqual(set(control.discover().nodes), {"测试"})
        path.write_text(header + item + "- {name: 'incomplete")
        with self.assertRaisesRegex(control.ControlError, "节点列表"):
            sub.parse(path.read_bytes())
        with self.assertRaisesRegex(control.ControlError, "沿用缓存"):
            route_tool.change_source("refresh")
        self.assertEqual(set(control.discover().nodes), {"测试"})

    def test_select_clash_profiles_once_and_keep_valid_cached_source(self):
        root=Path(self.temp)/"verge"
        folder=root/"profiles"
        folder.mkdir(parents=True)
        first=dict(uid="u1",type="remote",url=self.url,file="p1.yaml",name="网络")
        second=dict(first,uid="u2",url=self.url+"2",file="p2.yaml")
        missing=dict(first,uid="u3",url=self.url+"3",file="../secret.yaml",name="坏源")
        (folder/"p2.yaml").write_bytes(self.listener.payload)
        self.listener.responses={"/profile?token=local-test2": b"expired", "/profile?token=local-test3":b"expired"}
        (root/"profiles.yaml").write_text(yaml.safe_dump({"current":"u1","items":[
            dict(first,uid="dup"),second,missing,first,{"uid":"local","type":"local"}]}))
        with patch.object(control,"_data_dir",return_value=root):
            catalog=control.clash_sources()
            self.assertEqual(len(catalog),3)
            self.assertTrue(catalog[0].active)
            self.assertNotIn("local-test",repr(catalog))
            self.assertIsNone(catalog[-1].cache)
            with self.assertRaises(control.ControlError):
                route_tool.change_source("import-clash-list",["stale"])
            with patch.object(sub,"apply_pool", wraps=sub.apply_pool) as apply:
                message=route_tool.change_source("import-clash-list",[i.key for i in catalog])
                self.assertEqual(apply.call_count,1)
        self.start.assert_called_once()
        srcs = sub.load()["sources"]
        self.assertEqual([s["label"] for s in srcs],["网络","网络 (2)"])
        self.assertGreater(srcs[1]["attempt"],0)
        self.assertIn("缓存",message)
        self.assertIn("坏源 未能导入",message)
        self.assertNotIn("local-test",message)
        self.assertEqual(len(control.discover().nodes),4)

    def test_same_names_failed_refresh_and_removal(self):
        doc = self.add_two()
        self.assertEqual(len(doc["sources"]), 2)
        self.assertEqual(set(doc["owners"]), {"A","B","【同事】A"})
        control.switch(control.discover(), "【同事】A")
        self.listener.responses["/profile?token=local-test"] = b"expired"
        self.listener.responses["/second?token=local-test"] = self.feed("127.0.0.2", self.other.server_port, ["A","D"])
        msg = route_tool.change_source("refresh")
        self.assertIn("我的 更新失败",msg)
        inv = control.discover()
        self.assertEqual(inv.current, "【同事】A")
        self.assertEqual(set(inv.nodes),{"A","B","【同事】A","【同事】D"})
        with self.assertRaises(control.ControlError):
            route_tool.change_source("remove")
        route_tool.change_source("remove",label="我的")
        self.assertEqual(set(control.discover().nodes), {"【同事】A","【同事】D"})
        self.assertEqual(control.discover().current, "【同事】A")
        route_tool.change_source("import", self.two)
        self.assertEqual(len(sub.load()["sources"]), 1)

    def test_legacy_upgrade_keeps_unprefixed_route_and_context(self):
        import hashlib
        nodes, skipped = sub.download(self.url)
        legacy_id = hashlib.sha256(self.url.encode()).hexdigest()
        sub.save(dict(id=legacy_id, url=self.url, nodes=nodes, skipped=skipped, updated=time.time()))
        self.unit("start")
        sub.wait_ready()
        control.switch(control.discover(),"B")
        self.two = self.url.replace("profile","added")
        route_tool.change_source("import", self.two,"同事")
        inv = control.discover()
        self.assertEqual(inv.profile_id, "subscription-"+legacy_id)
        self.assertEqual(inv.current, "B")
        self.assertEqual(len(inv.nodes),4)
        self.assertEqual(json.loads((sub.directory()/"source.json").read_text())["version"],2)

    def test_explicit_switch_validates_report_and_persists_manual_hold(self):
        self.add_two()
        inv = control.discover()
        generation = route_tool.selection()
        state = route_tool.sync_history(inv, time.time())
        context = state["context"]
        target = "【同事】A"
        key = route_tool.scoped_file("report", "gemini")
        route_tool.save_json(key, {"preset":"gemini","context":context, "current":inv.current,
                                  "table":[], "standby":target})
        for signature in ("", "stale"):
            with self.assertRaises(control.ControlError):
                route_tool.select_node(target, generation, context, signature)
        route_tool.select_node(target,generation,context,state["signatures"][target])
        self.assertEqual(control.discover().current,target)
        result = route_tool.read_json(key)
        self.assertEqual(result["current"],target)
        self.assertIsNone(result["standby"])
        self.assertGreater(result["manual_until"],time.time()+3500)

    def test_dual_core_takeover_refresh_rollback_and_restore(self):
        doc = self.add_two()
        gpt = sub.GROUPS["openai"]
        choices = sub.group_choices()
        choices[gpt] = "【同事】A"
        with patch.object(control, "_uplink", return_value="lo"):
            sub.change_engine(doc, "sing-box", choices)
            self.assertEqual(Path(f"/proc/{self.proc.pid}/exe").resolve(), SRC / "runtime/sing-box")
            sub.confirm_listener(self.proc.pid)
            self.assertEqual(control.discover(preset="openai").current, choices[gpt])
            def request(host):
                return subprocess.check_output(["curl","-qsS","--fail","--max-time","3","--noproxy","",
                    "-x",f"http://127.0.0.1:{sub.proxy_port()}", f"http://{host}/fixture"])
            self.assertEqual(request("chatgpt.com"), b"backup-path")
            self.assertEqual(request("api.anthropic.com"), b"primary-path")
            self.assertEqual(request("gemini.google.com"), b"primary-path")
            control.switch(control.discover(preset="claude"), choices[gpt])
            self.assertEqual(request("claude.ai"), b"backup-path")
            self.listener.responses["/second?token=local-test"] = self.feed("127.0.0.2",self.other.server_port,["A","C"])
            doc, _ = sub.refresh_sources("同事")
            self.assertIn("【同事】C",control.discover().nodes)
            self.assertEqual(request("claude.ai"), b"backup-path")
            old = sub.wait_ready
            def failed_start():
                if sub.engine_state()["name"] == "mihomo":
                    raise control.ControlError("simulated failed startup")
                return old()
            with patch.object(sub,"wait_ready",side_effect=failed_start):
                with self.assertRaisesRegex(control.ControlError, "恢复原内核"):
                    sub.change_engine(doc, "mihomo", sub.group_choices())
            self.assertEqual(request("chatgpt.com"), b"backup-path")
            route_tool.core_operation("restore","openai")
            self.assertEqual(sub.engine_state()["name"], "mihomo")
            self.assertEqual(request("chatgpt.com"), b"backup-path")

    def test_singbox_dial_fault_wakes_gpt_only(self):
        doc = self.add_two()
        with patch.object(control, "_uplink",return_value="lo"):
            sub.change_engine(doc,"sing-box",sub.group_choices())
        route_tool.save_json("schedule.json", {"enabled":True})
        listener = pool_faults.FaultListener()
        stop = threading.Event()
        reader = threading.Thread(target=listener.follow, args=(stop,), daemon=True)
        reader.start()
        try:
            self.listener.shutdown()
            self.listener.server_close()
            deadline = time.monotonic() + 6
            while not listener.pending and time.monotonic() < deadline:
                subprocess.run(["curl","-qsS","--noproxy","","--max-time","1","-x",f"http://127.0.0.1:{sub.proxy_port()}",
                                "https://chatgpt.com/fixture"], capture_output=True)
                time.sleep(.1)
            self.assertEqual(set(listener.pending), {"openai"})
        finally:
            stop.set()
            reader.join(4)
        self.assertFalse(reader.is_alive())

    def test_singbox_marks_unmapped_nodes_and_validates_supported_protocols(self):
        shared = dict(server="192.0.2.1",port=443)
        uid = "00000000-0000-4000-8000-000000000001"
        configs = [dict(type="http"),dict(type="socks5"),dict(type="ss",cipher="aes-128-gcm",password="test"),
                   dict(type="trojan",password="test"),dict(type="hysteria2",password="test"),
                   dict(type="vmess",uuid=uid,network="ws",**{"ws-opts":{"path":"/edge"}}),
                   dict(type="vless",uuid=uid,tls=True,network="grpc",**{"grpc-opts":{"grpc-service-name":"svc"}}),
                   dict(type="ssr"),dict(type="ss",plugin="untranslated-plugin",cipher="aes-128-gcm")]
        nodes = [dict(shared, **cfg, name=str(i)) for i,cfg in enumerate(configs)]
        supported, skipped = sub.eligible_nodes({"nodes":nodes}, "sing-box")
        self.assertEqual(set(skipped), {"7","8"})
        self.assertEqual(len(supported), 7)
        state = dict(name="sing-box", **sub.singbox.private_controller())
        with sub.rendered_file({"nodes":nodes},state) as cfg:
            sub.check_file(cfg.name, state)

    def test_both_probe_cores_send_authenticated_requests(self):
        import probe
        node = dict(name="A",type="http",server="relay.test",port=self.listener.server_port)
        for engine in ("mihomo","sing-box"):
            with self.subTest(engine=engine), probe._listeners({"A":node},{"relay.test":"127.0.0.1"},"lo",
                    sub.core_runtime.binary(engine)) as (ports,token,pid):
                self.assertEqual(Path(f"/proc/{pid}/exe").resolve(), SRC/"runtime"/engine)
                args = ["curl","-qsS","--fail","--max-time","4","--noproxy","",
                        "-x",f"http://127.0.0.1:{ports['A']}"]
                url = "http://192.0.2.1/test"
                self.assertNotEqual(subprocess.run(args+[url], capture_output=True).returncode, 0)
                self.assertEqual(subprocess.check_output(args+["-U",f"probe:{token}",url]), self.listener.payload)

    def test_comparison_is_bound_to_fresh_success_and_unchanged_nodes(self):
        self.add_two()
        metric = dict(ok=True,seconds=.22,error="")
        rows = [dict(gemini=metric,antigravity=metric)] * 2
        with patch.object(route_tool.probe, "_address",return_value="127.0.0.1"), patch.object(
                route_tool.probe,"measure",return_value=rows) as measure:
            message = route_tool.core_operation("compare","openai")
            self.assertIn("sing-box",message)
            self.assertEqual({c.kwargs["engine"] for c in measure.call_args_list},{"sing-box","mihomo"})
            for c in measure.call_args_list:
                self.assertEqual((list(c.args[0]),c.kwargs["preset"],c.kwargs["rounds"]),(["A"],"openai",2))
            with self.assertRaises(control.ControlError):
                route_tool.core_operation("use","claude")
            control.switch(control.discover(preset="openai"),"B")
            with self.assertRaises(control.ControlError):
                route_tool.core_operation("use","openai")
            measure.return_value = []
            route_tool.core_operation("compare","openai")
            with self.assertRaises(control.ControlError):
                route_tool.core_operation("use","openai")
            measure.return_value = rows
            route_tool.core_operation("compare","openai")
            with patch.object(control,"_uplink",return_value="lo"):
                route_tool.core_operation("use","openai")
            self.assertEqual(control.discover(preset="openai").current,"B")

    def test_background_recovery_reaches_both_endpoints_through_actual_mixed_port(self):
        from targets import Endpoint, Preset
        import copy
        doc = self.add_two()
        self.assertTrue(route_tool.scheduled_enabled())
        self.assertFalse((route_tool.STATE / "schedule.json").exists())
        (route_tool.STATE / "request-full").unlink(missing_ok=True)
        endpoints = (Endpoint("page", "http://chatgpt.com/page", "chatgpt-page"),
                     Endpoint("service", "http://api.openai.com/test", "chatgpt-page"))
        self.listener.fixture_html = True
        self.listener.payload = b"<html><title>ChatGPT</title></html>"
        self.other.fixture_html = True
        self.other.payload = self.listener.payload
        with patch.dict(route_tool.PRESETS,openai=Preset("gpt","",endpoints)), patch.object(
                control,"_uplink",return_value="lo"), patch.object(
                route_tool.probe,"_address",side_effect=lambda h,_: h):
            self.assertTrue(route_tool.live_service_ok("openai"))
            # The live core still answers its controller but all of its relay ports are stale.
            # Isolated probes for *both* cores can still use the valid saved subscription.
            broken = copy.deepcopy(doc)
            for n in broken["nodes"]:
                n["port"] = 1
            with sub.rendered_file(broken) as f:
                sub.api_put("/configs?force=true", {"path":f.name})
            self.assertFalse(route_tool.live_service_ok("openai"))
            self.assertTrue(route_tool.run_scan(scheduled=True,pool_target="openai"))
            self.assertEqual(sub.engine_state()["name"],"sing-box")
            self.assertTrue(route_tool.live_service_ok("openai"))
            event = route_tool.read_json("core-recovery.json")
            self.assertIn("自动切换",event["reason"])
            self.assertGreater(event["retry_after"],time.time())
            with patch.object(route_tool,"test_engine") as probe:
                self.assertFalse(route_tool.automatic_recovery("openai",["A"]))
                probe.assert_not_called()

    def add_region_fixture(self):
        doc = self.add_two()
        far = "【同事】A"
        now = time.time()
        state = {"regions": {n: {"country": code, "checked": now}
                             for n, code in (("A","JP"), ("B","JP"), (far,"US"))},
                 "signatures": {n["name"]:route_tool.digest(n) for n in doc["nodes"]}}
        for preset in route_tool.PRESETS:
            route_tool.save_json(route_tool.scoped_file("state",preset), state)
            route_tool.save_json(route_tool.scoped_file("report",preset), {"standby":far})
        return {n["name"]: n for n in doc["nodes"]}, far

    def test_core_recovery_tries_same_exit_region_after_each_primary(self):
        _, far = self.add_region_fixture()
        with patch.object(route_tool, "live_service_ok", return_value=False), patch.object(
                route_tool, "test_engine", return_value=([], "timeout")) as probe:
            for preset in route_tool.PRESETS:
                with self.subTest(preset=preset):
                    route_tool.save_json("core-recovery.json", {})
                    probe.reset_mock()
                    self.assertFalse(route_tool.automatic_recovery(preset, [far,"B"]))
                    self.assertEqual([call.args[1]["name"] for call in probe.call_args_list], ["A","B",far])

    def test_other_service_core_recovery_preserves_regions_of_incompatible_selectors(self):
        nodes, far = self.add_region_fixture()
        ok = {k: {"ok": True} for k in route_tool.ENDPOINTS}
        with patch.object(sub, "eligible_nodes", return_value=({n:nodes[n] for n in (far,"B")}, {"A":"unsupported"})), patch.object(
                route_tool, "live_service_ok", return_value=False), patch.object(
                route_tool, "test_engine", return_value=([ok,ok],"")), patch.object(
                route_tool, "connection_activity", return_value={}), patch.object(sub, "change_engine") as change:
            for preset in route_tool.PRESETS:
                with self.subTest(preset=preset):
                    route_tool.save_json("core-recovery.json", {})
                    choices = {g:far if k == preset else "A" for k,g in sub.GROUPS.items()}
                    with patch.object(sub, "group_choices", return_value=choices):
                        self.assertTrue(route_tool.automatic_recovery(preset, [far]))
                    self.assertEqual(change.call_args.args[3], (sub.GROUPS[preset], far))
                    expected = {g:"B" for k,g in sub.GROUPS.items() if k != preset}
                    self.assertEqual(change.call_args.kwargs["replacements"], expected)

    def test_shared_exit_cache_requires_matching_path_and_node_and_keeps_service_health_independent(self):
        self.add_two()
        now = time.time()
        src = control.discover(preset="gemini")
        cached = route_tool.sync_history(src, now, "gemini")
        for n in src.nodes:
            cached["regions"][n] = {"country":"JP", "checked":now}
            cached["history"][n] = [{"ts": now, "gemini":1.0, "antigravity":0.2}]
        cached["signatures"]["B"] = "old configuration"
        cached["owners"]["【同事】A"] = "old provider"
        route_tool.save_json(route_tool.scoped_file("state","gemini"), cached)
        for preset in ("claude","openai"):
            inv = control.discover(preset=preset)
            shared = route_tool.sync_history(inv, now, preset)
            self.assertEqual(route_tool.fresh_countries(shared, now), {"A":"JP"})
            self.assertFalse(shared["history"])
            self.assertFalse(route_tool.sync_history(inv, now+86400, preset)["regions"])
            inv.uplink = "different-interface"
            self.assertFalse(route_tool.sync_history(inv, now, preset)["regions"])

    def test_automatic_recovery_respects_work_and_user_settings(self):
        self.add_two()
        ok = {k:{"ok":True} for k in route_tool.ENDPOINTS}
        with patch.object(route_tool,"live_service_ok",return_value=False), patch.object(
                route_tool,"test_engine",return_value=([ok,ok],"")) as measure, patch.object(
                route_tool,"connection_activity",side_effect=[{"c":(0,10)},{"c":(0,80)}]), patch.object(
                sub,"change_engine") as change:
            route_tool.set_preference("auto_core",False)
            self.assertFalse(route_tool.automatic_recovery("openai",["A"]))
            route_tool.set_preference("auto_core",True)
            route_tool.set_paused(True)
            self.assertFalse(route_tool.automatic_recovery("openai",["A"]))
            route_tool.set_paused(False)
            measure.assert_not_called()
            # Manual selection protection on a service does not block emergency
            # core recovery when the live proxy is failing; active transfers still defer it.
            key = route_tool.scoped_file("report","claude")
            route_tool.save_json(key,dict(manual_until=time.time()+60))
            self.assertFalse(route_tool.automatic_recovery("openai",["A"]))
            route_tool.save_json(key,{})
            measure.assert_called_once()
            change.assert_not_called()

    def test_backup_failure_and_transient_main_failure_do_not_restart(self):
        self.add_two()
        ok = {k:{"ok":True} for k in route_tool.ENDPOINTS}
        with patch.object(sub,"change_engine") as change, patch.object(
                route_tool,"test_engine",return_value=([],"timeout")) as backup, patch.object(
                route_tool,"live_service_ok",return_value=False) as live:
            self.assertFalse(route_tool.automatic_recovery("openai",["A"]))
            change.assert_not_called()
            backup.assert_called()
            route_tool.save_json("core-recovery.json",{})
            live.side_effect = [False,True]
            backup.return_value = [ok,ok], ""
            self.assertFalse(route_tool.automatic_recovery("openai",["A"]))
            change.assert_not_called()

    def test_dead_controller_recovers_from_background_scan(self):
        self.add_two()
        (route_tool.STATE / "request-full").unlink(missing_ok=True)
        route_tool.save_json(route_tool.scoped_file("report","openai"), {"current":"B"})
        self.stop()
        ok = {k:{"ok":True} for k in route_tool.ENDPOINTS}
        with patch.object(route_tool, "test_engine",return_value=([ok,ok],"")), patch.object(
                route_tool, "live_service_ok",side_effect=[False,False,True]), patch.object(
                control,"_uplink",return_value="lo"):
            self.assertTrue(route_tool.run_scan(scheduled=True,pool_target="openai"))
            self.assertEqual(sub.engine_state()["name"],"sing-box")
            self.assertEqual(control.discover(preset="openai").current,"B")

    def test_failed_public_port_verification_restores_original_engine(self):
        doc = self.add_two()
        with patch.object(control,"_uplink",return_value="lo"):
            with self.assertRaisesRegex(control.ControlError,"恢复原内核"):
                sub.change_engine(doc,"sing-box",sub.group_choices(),verify=lambda:False)
        self.assertEqual(sub.engine_state()["name"],"mihomo")
        self.assertEqual(control.discover(preset="claude").current,"A")

    def test_local_file_import_refresh_cache_and_coexistence(self):
        source = Path(self.temp) / "我的节点.yaml"
        source.write_bytes(self.listener.payload)
        with patch.object(sub,"download",side_effect=AssertionError("local file fetched as URL")):
            route_tool.change_source("import-file", str(source), "本地")
            identity = sub.load()["sources"][0]["id"]
            self.assertEqual(set(control.discover().nodes), {"A","B"})
            self.assertTrue(route_tool.request_pending("gemini"))
            self.assertTrue(route_tool.auto_core_enabled())
            self.set_nodes("B","C")
            source.write_bytes(self.listener.payload)
            route_tool.change_source("refresh",label="本地")
            self.assertEqual(set(control.discover().nodes), {"B","C"})
            route_tool.change_source("import-file", str(source))
            self.assertEqual(len(sub.load()["sources"]),1)
            self.assertEqual(sub.load()["sources"][0]["id"],identity)
            source.unlink()
            with self.assertRaises(control.ControlError):
                route_tool.change_source("refresh",label="本地")
            self.assertEqual(set(control.discover().nodes), {"B","C"})
        route_tool.change_source("import", self.url, "网络")
        self.assertEqual(len(sub.load()["sources"]),2)
        route_tool.change_source("remove",label="本地")
        self.assertEqual(sub.load()["sources"][0]["url"],self.url)

    def test_qr_image_import_uses_same_source_as_url(self):
        import qr_import
        from urllib.request import urlopen
        path = Path(self.temp)/"code.png"
        path.write_bytes(QR_IMAGE)
        expected = "https://example.invalid/subscription"
        self.assertEqual(qr_import.image_url(path), expected)
        def local_response(request, timeout):
            self.assertEqual(request.full_url, expected)
            return urlopen(self.url,timeout=timeout)
        with patch.object(sub, "urlopen", side_effect=local_response):
            route_tool.change_source("import-qr", str(path), "扫码")
            route_tool.change_source("import", expected)
        self.assertEqual(set(control.discover().nodes), {"A","B"})
        self.assertEqual(len(sub.load()["sources"]),1)
        self.assertEqual(sub.load()["sources"][0]["url"], expected)
        self.assertTrue(route_tool.request_pending("gemini"))
        self.assertTrue(route_tool.auto_core_enabled())
        uri = b"clash://install-config?url=https%3A%2F%2Fexample.invalid%2Fsubscription"
        self.assertEqual(qr_import.subscription_url(uri),expected)
        for payload in (b"not a URL", b"file:///tmp/config.yaml", b"clash://install-config?url=abc"):
            with self.assertRaises(control.ControlError):
                qr_import.subscription_url(payload)
        path.write_text("not an image")
        with self.assertRaises(control.ControlError):
            route_tool.change_source("import-qr", str(path))
        self.assertEqual(len(sub.load()["sources"]),1)

    def test_rules_classify_mainland_domains_and_ipv4_ipv6_without_wan(self):
        doc = self.add_two()
        self.stop()
        for engine in ("mihomo","sing-box"):
            with self.subTest(engine=engine), patch.object(control,"_uplink",return_value="lo"):
                state = {"name":engine}
                if engine == "sing-box":
                    state.update(sub.singbox.private_controller())
                sub.write_engine(state)
                with sub.rendered_file(doc,state) as rendered:
                    cfg = yaml.safe_load(Path(rendered.name).read_text())
                # Observe which rule fired without making a real connection to the public destination.
                # Only replace the DIRECT action with our second loopback proxy fixture.
                if engine == "mihomo":
                    cfg["rules"] = [r.replace(",DIRECT",",【同事】A") for r in cfg["rules"]]
                else:
                    for rule in cfg["route"]["rules"]:
                        if rule.get("outbound") == "DIRECT":
                            rule["outbound"] = "【同事】A"
                path = sub.directory() / "fixture.json"
                path.write_text(json.dumps(cfg,ensure_ascii=False))
                self.proc = subprocess.Popen(sub.core_args(path,state),env=sub.runtime_env(),
                                             stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                try:
                    sub.wait_ready()
                    web_group = sub.desktop_routes.selector(doc["nodes"])
                    self.assertEqual(sub.api_get("/proxies/" + web_group)["now"], sub.GROUPS["gemini"])
                    for host,body in (("www.baidu.com",b"backup-path"),("shop.example.cn",b"backup-path"),
                                      ("114.114.114.114",b"backup-path"),("[240e::1]",b"backup-path"),
                                      ("8.8.8.8",b"primary-path"),("outside.invalid",b"primary-path")):
                        with self.subTest(host=host):
                            result = subprocess.check_output(["curl","-qsS","--fail","--max-time","3",
                                "--noproxy","","-x",f"http://127.0.0.1:{sub.proxy_port()}",f"http://{host}/route"])
                            self.assertEqual(result,body)
                finally:
                    self.stop()

    def test_history_observes_application_and_route_on_both_cores(self):
        import connection_history as history
        import subscription_stats as stats
        doc = self.add_two()
        catalog = history.Catalog()
        catalog.refresh()
        recorder = stats.Recorder()
        self.addCleanup(recorder.close)
        recorder.sync_tests(catalog, time.time())
        recorder.observe([], catalog, int(time.time())-1)
        expected = 0
        for engine in ("mihomo", "sing-box"):
            with self.subTest(engine=engine), patch.object(control, "_uplink", return_value="lo"):
                if engine == "sing-box":
                    sub.change_engine(doc, engine, sub.group_choices())
                choices = sub.group_choices()
                self.listener.stream_release = threading.Event()
                args = ["curl", "-qNsS", "--max-time", "8", "--noproxy", "", "-x",
                        f"http://127.0.0.1:{sub.proxy_port()}", "http://chatgpt.com/long-stream"]
                with subprocess.Popen(args, stdout=subprocess.PIPE) as client:
                    try:
                        self.assertEqual(client.stdout.read(3), b"one")
                        conns = sub.api_get("/connections")["connections"]
                        match, = [c for c in conns if c["metadata"].get("host") == "chatgpt.com"]
                        apps = history.local_apps(sub.proxy_port())
                        self.assertEqual(history.attribution(match["metadata"], apps), ("curl", "process"))
                        self.assertEqual(catalog.describe(match["chains"]), ("GPT/Codex", choices[sub.GROUPS["openai"]]))
                        expected += 1
                        recorder.observe([match], catalog, int(time.time()))
                        recorder.observe([match], catalog, int(time.time()))
                        rows, _ = stats.report(1, "openai", time.time())
                        owner = doc["owners"][choices[sub.GROUPS["openai"]]]
                        self.assertEqual(next(r["connections"] for r in rows if r["id"] == owner), expected)
                    finally:
                        self.listener.stream_release.set()
                        client.communicate(timeout=4)

    def test_web_follows_live_ai_selection_and_lan_bypasses_it_on_both_cores(self):
        doc = self.add_two()
        def fetch(url):
            return subprocess.check_output(["curl","-qsS","--fail","--max-time","3","--noproxy","",
                                            "-x",f"http://127.0.0.1:{sub.proxy_port()}",url])
        ordinary = "http://outside.invalid/regular"
        for engine in ("mihomo","sing-box"):
            with self.subTest(engine=engine), patch.object(control,"_uplink",return_value="lo"):
                if engine == "sing-box":
                    sub.change_engine(doc,engine,sub.group_choices())
                    self.assertEqual(sub.general_follow(),"claude")
                    self.assertEqual(fetch(ordinary),b"primary-path")
                sub.set_general_follow("openai")
                control.switch(control.discover(preset="openai"),"【同事】A")
                self.assertEqual(fetch(ordinary),b"backup-path")
                self.assertEqual(fetch("http://chatgpt.com/fixture"),b"backup-path")
                self.assertEqual(fetch(f"http://127.0.0.1:{self.listener.server_port}/local"),b"primary-path")
                sub.set_general_follow("claude")
                self.assertEqual(fetch(ordinary),b"primary-path")
                self.assertEqual(fetch("http://chatgpt.com/fixture"),b"backup-path")

    def test_decoupled_general_traffic_paused_source_low_cost_and_node_on_both_cores(self):
        import connection_history as history
        doc = self.add_two()
        second = next(s for s in doc["sources"] if s["label"] == "同事")
        # Pause 同事 from AI route selection while keeping it available for decoupled general web traffic.
        route_tool.change_source("disable", label="同事")
        doc = sub.load()
        self.assertEqual([n["name"] for n in doc["nodes"]], ["A", "B"])
        self.assertEqual([n["name"] for n in doc["extra_web_nodes"]], ["【同事】A"])

        def fetch(url):
            return subprocess.check_output(["curl", "-qsS", "--fail", "--max-time", "3", "--noproxy", "",
                                            "-x", f"http://127.0.0.1:{sub.proxy_port()}", url])

        ordinary = "http://outside.invalid/regular"
        src_key = "source:" + second["id"]
        for engine in ("mihomo", "sing-box"):
            with self.subTest(engine=engine), patch.object(control, "_uplink", return_value="lo"):
                if engine == "sing-box":
                    sub.change_engine(doc, engine, sub.group_choices())
                    self.assertEqual(sub.general_follow(), "node:【同事】A")
                    self.assertEqual(fetch(ordinary), b"backup-path")
                # 1) Bind general traffic to paused subscription 同事 -> general goes backup-path, AI stays primary-path.
                sub.set_general_follow(src_key)
                self.assertEqual(fetch(ordinary), b"backup-path")
                self.assertEqual(fetch("http://chatgpt.com/fixture"), b"primary-path")
                self.assertIn("普通非大陆流量", sub.source_status_note(doc, second))
                # Connection attribution maps paused-source general traffic cleanly to 同事.
                catalog = history.Catalog()
                catalog.refresh()
                self.assertEqual(catalog.owners.get("【同事】A"), second["id"])
                self.assertEqual(
                    catalog.describe(["【同事】A", f"AI-ROUTE-WEB-SRC-{second['id']}", catalog.web]),
                    ("普通", "【同事】A"),
                )
                # 2) Switch general traffic to independent low_cost auto-select.
                sub.set_general_follow("low_cost")
                self.assertEqual(fetch(ordinary), b"primary-path")
                # 3) Pin general traffic directly to fixed node 【同事】A.
                sub.set_general_follow("node:【同事】A")
                self.assertEqual(fetch(ordinary), b"backup-path")
                self.assertEqual(fetch("http://chatgpt.com/fixture"), b"primary-path")

    def test_usage_is_per_source_and_metadata_only_updates_do_not_rescan(self):
        self.listener.subscription_info = {"/profile?token=local-test":"upload=20;download=30;total=100;expire=0"}
        before = self.add_two()
        first, second = before["sources"]
        self.assertEqual(first["usage"], {"upload":20, "download":30, "total":100, "expire":0})
        self.assertEqual(second["usage"], {})
        self.start.reset_mock()
        self.listener.subscription_info["/profile?token=local-test"] = "Upload = 22; download=31; total=100; expire=1893456000"
        route_tool.change_source("refresh", label="我的")
        after = sub.load()
        usage = after["sources"][0]["usage"]
        self.assertEqual(usage, {"upload":22,"download":31,"total":100,"expire":1893456000})
        self.assertEqual(after["sources"][1], second)
        self.assertEqual(after["nodes"], before["nodes"])
        self.start.assert_not_called()
        self.listener.responses["/profile?token=local-test"] = b"invalid"
        with self.assertRaises(control.ControlError):
            route_tool.change_source("refresh", label="我的")
        self.assertEqual(sub.load()["sources"][0]["usage"], usage)

    def test_refresh_lock_reason_is_cached_per_source_until_success(self):
        from io import BytesIO
        from urllib.error import HTTPError
        self.listener.subscription_info = {"/profile?token=local-test":"upload=2;download=3;total=100"}
        doc = self.add_two()
        first = doc["sources"][0]
        body = b"Subscribe refresh is locked. Unlock it in your dashboard before fetching the subscription."
        with patch.object(sub, "urlopen", side_effect=HTTPError(self.url, 403, "Forbidden", {}, BytesIO(body))):
            with self.assertRaisesRegex(control.ControlError, "锁定订阅刷新"):
                route_tool.change_source("refresh", label="我的")
        saved = sub.load()["sources"][0]
        for key in ("nodes","usage","updated"):
            self.assertEqual(saved[key], first[key])
        self.assertIn("账户面板解锁", sub.refresh_warning(saved))
        self.assertNotIn("失败", route_tool.change_source("refresh", label="同事"))
        self.assertEqual(sub.load()["sources"][0], saved)
        route_tool.change_source("refresh", label="我的")
        saved = sub.load()["sources"][0]
        self.assertEqual(sub.refresh_warning(saved), "")
        self.assertNotIn("refresh_error", saved)

    def test_unrelated_http_refusal_does_not_claim_dashboard_lock_or_show_server_body(self):
        from io import BytesIO
        from urllib.error import HTTPError
        with patch.object(sub, "urlopen", side_effect=HTTPError(self.url, 403, "Forbidden", {}, BytesIO(self.url.encode()))):
            with self.assertRaises(control.ControlError) as raised:
                sub.download(self.url)
        self.assertIn("HTTP 403", str(raised.exception))
        self.assertNotIn("锁定", str(raised.exception))
        self.assertNotIn(self.url, str(raised.exception))

    def test_file_quota_annotations_and_unreported_expiry(self):
        raw = yaml.safe_dump({"proxies":[
            {"name":name,"type":"http","server":"127.0.0.1","port":8000}
            for name in ("套餐到期：长期有效","剩余流量：1.5 GB","node")
        ]}, allow_unicode=True)
        path = Path(self.temp)/"plan.yml"
        path.write_text(raw)
        route_tool.change_source("import-file",str(path))
        self.assertEqual(sub.load()["sources"][0]["usage"], {"expire":0,"remaining":1610612736})
        usage = sub.subscription_usage("total=-1; expire=9223372036854775807; download=3; upload=bad", [{"name":"node"}])
        self.assertEqual(usage, {"download":3})
        self.assertEqual(sub.subscription_usage("", [{"name":"套餐到期：2027-10-08"}]), {"expires_on":"2027-10-08"})

    def test_due_refresh_is_independent(self):
        doc = self.add_two()
        doc["sources"][0]["updated"] = time.time()-25000
        self.listener.responses["/profile?token=local-test"] = b"expired"
        sub.save(doc)
        with patch.object(sub, "download", wraps=sub.download) as fetch:
            self.assertIn("我的",sub.refresh_if_due())
            fetch.assert_called_once_with(self.url, usage={})
            sub.refresh_if_due()
            self.assertEqual(fetch.call_count,1)
        self.assertEqual(len(control.discover().nodes),3)

    def test_independent_ai_routes_and_established_stream_survive_switch(self):
        from http.client import HTTPConnection
        self.add_two()
        self.listener.stream_release = threading.Event()
        self.addCleanup(self.listener.stream_release.set)
        def request(host):
            proc = subprocess.run(["curl","-qsS","--noproxy","","--max-time","4","--fail",
                                   "-x",f"http://127.0.0.1:{sub.proxy_port()}",f"http://{host}/path"],
                                  capture_output=True,check=True)
            return proc.stdout
        connection = HTTPConnection("127.0.0.1",sub.proxy_port(),timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET","http://chatgpt.com/long-stream",headers={"Host":"chatgpt.com"})
        stream = connection.getresponse()
        self.assertEqual(stream.read(3),b"one")
        gpt = control.discover(preset="openai")
        control.switch(gpt,"【同事】A")
        self.assertEqual(request("chatgpt.com"),b"backup-path")
        self.assertEqual(request("api.openai.com"),b"backup-path")
        self.assertEqual(request("api.anthropic.com"),b"primary-path")
        self.assertEqual(request("daily-cloudcode-pa.googleapis.com"),b"primary-path")
        self.listener.stream_release.set()
        self.assertEqual(stream.read(),b"two")
        # Reloading refreshed subscriptions must retain all three choices.
        self.listener.responses["/second?token=local-test"] = self.feed("127.0.0.2", self.other.server_port, ["A","C"])
        route_tool.change_source("refresh",label="同事")
        self.assertEqual(control.discover(preset="openai").current, "【同事】A")
        self.assertEqual(control.discover(preset="claude").current, "A")
        self.assertEqual(control.discover(preset="gemini").current, "A")

    def test_forced_switch_drops_stale_stream_without_affecting_other_groups(self):
        from http.client import HTTPConnection, IncompleteRead
        self.add_two()
        self.listener.stream_release = threading.Event()
        self.addCleanup(self.listener.stream_release.set)
        gpt_conn = HTTPConnection("127.0.0.1", sub.proxy_port(), timeout=5)
        claude_conn = HTTPConnection("127.0.0.1", sub.proxy_port(), timeout=5)
        self.addCleanup(gpt_conn.close)
        self.addCleanup(claude_conn.close)
        gpt_conn.request("GET", "http://chatgpt.com/long-stream", headers={"Host": "chatgpt.com"})
        claude_conn.request("GET", "http://claude.ai/long-stream", headers={"Host": "claude.ai"})
        gpt_stream = gpt_conn.getresponse()
        claude_stream = claude_conn.getresponse()
        self.assertEqual(gpt_stream.read(3), b"one")
        self.assertEqual(claude_stream.read(3), b"one")
        gpt = control.discover(preset="openai")
        sub.switch(gpt, "【同事】A", close_stale=True)
        self.listener.stream_release.set()
        with self.assertRaises((IncompleteRead, OSError)):
            data = gpt_stream.read()
            if data == b"two":
                self.fail("stale stream in switched group should have been closed")
            raise IncompleteRead(data, 3 - len(data))
        self.assertEqual(claude_stream.read(), b"two")

    def test_remove_subscription_preempts_live_probe_promptly(self):
        import probe
        import storage
        self.add_two()
        hang = socket.socket()
        hang.bind(("127.0.0.1", 0))
        hang.listen(4)
        self.addCleanup(hang.close)
        nodes = {
            f"slow-{i}": {"name": f"slow-{i}", "type": "http", "server": "127.0.0.1", "port": hang.getsockname()[1]}
            for i in range(4)
        }
        baseline = storage.cancel_token()
        started = threading.Event()
        outcome = []

        def run_probe():
            with storage.scan_lock(wait=True):
                started.set()
                try:
                    probe.measure(
                        nodes,
                        resolve=lambda h: "198.51.100.1",
                        workers=2,
                        timeout=8,
                        rounds=1,
                        interface="lo",
                        cancelled=lambda: storage.cancel_token() != baseline,
                    )
                except probe.ScanCancelled:
                    outcome.append("cancelled")
                except BaseException as exc:
                    outcome.append(exc)

        # Override _address loopback guard for local hang socket.
        with patch.object(probe, "_address", return_value="127.0.0.1"):
            worker = threading.Thread(target=run_probe, daemon=True)
            worker.start()
            self.assertTrue(started.wait(timeout=3))
            time.sleep(0.3)
            t0 = time.monotonic()
            route_tool.change_source("remove", label="同事")
            elapsed = time.monotonic() - t0
            worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome, ["cancelled"])
        self.assertLess(elapsed, 3.0)
        self.assertEqual(len(sub.load()["sources"]), 1)

    def test_background_scan_survives_navigation_and_keeps_other_groups(self):
        self.add_two()
        route_tool.select_preset("claude")
        route_tool.save_json("schedule.json",{"enabled":True})
        def measure(nodes, *, on_result, rounds, **kwargs):
            route_tool.select_preset("gemini")
            for _ in range(rounds):
                for node in nodes:
                    ok = node.startswith("【同事】")
                    metric = dict(ok=ok,seconds=.2,error="" if ok else "timeout")
                    on_result(dict(node=node,preset="openai",gemini=metric,antigravity=metric))
        with patch.object(route_tool.probe,"measure",side_effect=measure):
            self.assertTrue(route_tool.run_scan(scheduled=True,pool_target="openai"))
        self.assertEqual(route_tool.get_preset(),"gemini")
        self.assertEqual(control.discover(preset="claude").current,"A")
        self.assertEqual(control.discover(preset="openai").current,"【同事】A")
        self.assertEqual(route_tool.read_report("openai")["current"],"【同事】A")

    def test_actual_failed_request_triggers_cross_provider_failover(self):
        self.add_two()
        def request(port, host="gemini.google.com"):

            return subprocess.run(["curl","-qsS","--noproxy","","--max-time","2","--fail","--proxy",
                                   f"http://127.0.0.1:{port}",f"http://{host}:443/path"],
                                  capture_output=True)
        reviewed = []
        def measure(nodes, *, on_result, rounds, transport, **kwargs):
            # Only the test endpoint is substituted. Each reachability sample
            # actually goes through its own real probe core and upstream proxy.
            reviewed.append(list(nodes))
            from contextlib import ExitStack
            with ExitStack() as cores:
                endpoints = {}
                for n, cfg in nodes.items():
                    ports, auth, _ = cores.enter_context(route_tool.probe._listeners(
                        {n:cfg},{cfg["server"]:cfg["server"]},"lo",sub.core_runtime.binary()))
                    endpoints[n] = f"http://probe:{auth}@127.0.0.1:{ports[n]}"
                for _ in range(rounds):
                    for n in nodes:
                        res = subprocess.run(["curl","-qsS","--noproxy","","--max-time","2","--fail",
                                              "--proxy", endpoints[n],"http://192.0.2.1/path"],capture_output=True)
                        ok = res.returncode == 0
                        metric = dict(ok=ok,seconds=.2,error="" if ok else "connect")
                        on_result(dict(node=n, gemini=metric, antigravity=metric))
        with patch.object(route_tool.probe,"measure",side_effect=measure):
            route_tool.run_scan(force=True)
            self.assertEqual(request(sub.proxy_port()).stdout, b"primary-path")
            self.assertEqual(route_tool.read_report("gemini")["trend"][-1]["seconds"], .2)
            self.assertEqual(route_tool.read_report("gemini")["standby"], "【同事】A")
            self.listener.shutdown()
            self.listener.server_close()
            route_tool.save_json("schedule.json", {"enabled":True})
            signals = pool_faults.FaultListener()
            stop = threading.Event()
            threads = [threading.Thread(target=fn,args=(stop,),daemon=True)
                       for fn in (signals.follow, signals.run)]
            for thread in threads:
                thread.start()
            started = time.monotonic()
            try:
                # Deliberately hold the scan lock over the first application
                # errors: the receiver must retain them, not drop the wake-up.
                with route_tool.scan_lock() as acquired:
                    self.assertTrue(acquired)
                    while not signals.pending and time.monotonic() - started < 14:
                        res = request(sub.proxy_port())
                        self.assertNotEqual(res.stdout, b"primary-path")
                        time.sleep(.08)
                    self.assertIn("gemini",signals.pending)
                while control.discover().current == "A" and time.monotonic()-started < 35:
                    time.sleep(.1)
                self.assertEqual(request(sub.proxy_port()).stdout,b"backup-path")
                elapsed = time.monotonic() - started
            finally:
                stop.set()
                for thread in threads:
                    thread.join(4)
                self.assertFalse(any(t.is_alive() for t in threads))
            print(f"isolated failover after real dial failure: {elapsed:.2f}s")
            self.assertEqual(control.discover().current, "【同事】A")
            self.assertEqual(set(reviewed[-1]),{"A","【同事】A"})
            self.assertIn("代理连接失败触发复测",route_tool.read_report("gemini")["reason"])
            self.assertEqual(control.discover(preset="claude").current,"A")
            self.assertEqual(request(sub.proxy_port()).stdout, b"backup-path")
            trend = route_tool.read_report("gemini")["trend"]
            self.assertEqual(len(trend),2)
            self.assertIsNone(trend[-1]["seconds"])
            self.assertEqual(trend[-1]["node"],"A")

    def test_unchanged_refresh_finishes_during_scan_without_requeuing(self):
        from concurrent.futures import ThreadPoolExecutor
        route_tool.change_source("import", self.url)
        old = sub.load()["sources"][0]["updated"]
        generation = route_tool.selection()
        (route_tool.STATE / "request-full").unlink()
        self.start.reset_mock()
        with ThreadPoolExecutor(1) as worker:
            with route_tool.scan_lock() as acquired:
                self.assertTrue(acquired)
                message = worker.submit(route_tool.change_source, "refresh").result(timeout=3)
                self.assertIn("无变化", message)
        self.assertGreater(sub.load()["sources"][0]["updated"], old)
        self.assertEqual(route_tool.selection(), generation)
        self.assertFalse(route_tool.request_pending("gemini"))
        self.start.assert_not_called()

    def test_queued_refresh_cannot_restore_removed_source(self):
        from concurrent.futures import ThreadPoolExecutor
        route_tool.change_source("import", self.url, "原订阅")
        fetched = threading.Event()
        release = threading.Event()
        original = sub.prepare_refresh
        def delayed(*args):
            prepared = original(*args)
            fetched.set()
            release.wait(4)
            return prepared
        with patch.object(sub, "prepare_refresh", side_effect=delayed), ThreadPoolExecutor(1) as worker:
            update = worker.submit(route_tool.change_source, "refresh", None, "原订阅")
            try:
                self.assertTrue(fetched.wait(3))
                route_tool.change_source("remove", label="原订阅")
            finally:
                release.set()
            with self.assertRaises(control.ControlError):
                update.result(timeout=3)
        self.assertFalse(sub.enabled())

    def test_import_switch_refresh_rollback_remove(self):
        route_tool.change_source("import",self.url)
        self.start.assert_called_once()
        inv = control.discover()
        self.assertEqual(set(inv.nodes), {"A","B"})
        self.assertEqual(sub.config(sub.load()).get("external-controller"),None)
        self.assertEqual((sub.directory()/"source.json").stat().st_mode & 0o777,0o600)
        self.assertTrue(route_tool.request_pending("gemini"))
        control.switch(inv,"B")
        self.assertEqual(control.current_choice(inv),"B")
        self.listener.payload = b"invalid"
        with self.assertRaisesRegex(control.ControlError,"Clash / Mihomo"):
            route_tool.change_source("refresh")
        self.assertEqual(control.current_choice(inv),"B")
        self.set_nodes("B","C")
        route_tool.change_source("refresh")
        self.assertEqual(set(control.discover().nodes),{"B","C"})
        route_tool.change_source("remove")
        self.assertFalse(sub.enabled())
        self.assertFalse(route_tool.request_pending("gemini"))
        self.assertEqual(route_tool.scoped_file("report","gemini"),"report.json")


    def test_exhausted_and_expired_source_excluded_then_immediately_restored_on_refresh(self):
        self.listener.subscription_info = {
            "/profile?token=local-test": "upload=20;download=30;total=100;expire=0",
            "/second?token=local-test": "upload=10;download=10;total=100;expire=0",
        }
        self.add_two()
        self.assertEqual(set(control.discover().nodes), {"A", "B", "【同事】A"})
        # Exhaust the first source: live core immediately drops its nodes and keeps the active source.
        self.start.reset_mock()
        self.listener.subscription_info["/profile?token=local-test"] = "upload=60;download=40;total=100;expire=0"
        msg = route_tool.change_source("refresh", label="我的")
        self.assertIn("已自动暂停：我的", msg)
        self.assertEqual(set(control.discover().nodes), {"【同事】A"})
        self.start.assert_called_once()
        # Top up the first source and manually refresh: immediately re-included in live core and rescanned.
        self.start.reset_mock()
        self.listener.subscription_info["/profile?token=local-test"] = "upload=0;download=0;total=100;expire=0"
        msg = route_tool.change_source("refresh", label="我的")
        self.assertIn("已恢复纳入：我的", msg)
        self.assertEqual(set(control.discover().nodes), {"A", "B", "【同事】A"})
        self.start.assert_called_once()
        # Expire the second source: immediately excluded while first remains active.
        self.start.reset_mock()
        self.listener.subscription_info["/second?token=local-test"] = "upload=10;download=10;total=100;expire=1000000000"
        msg = route_tool.change_source("refresh", label="同事")
        self.assertIn("已自动暂停：同事", msg)
        self.assertEqual(set(control.discover().nodes), {"A", "B"})
        self.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
