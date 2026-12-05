"""Exercise subscription download, real core start/reload and selector isolation locally."""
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

SRC = Path(__file__).resolve().parents[1] / "outputs/gemini-route"
sys.path.insert(0, str(SRC))
import control
import pool_faults
import route_tool
import subscription as sub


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
        self.stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=self.temp, XDG_RUNTIME_DIR=self.temp))
        self.stack.enter_context(patch.object(route_tool, "STATE", Path(self.temp)/"gemini-route"))
        self.start = self.stack.enter_context(patch.object(route_tool, "start_worker"))
        self.proc = None
        self.stack.callback(self.stop)
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.stack.enter_context(patch.object(sub, "PORT", free.getsockname()[1]))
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
                f"import subscription as s; s.control._uplink=lambda _: 'lo'; s.PORT={sub.PORT}; s.serve()"],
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
            get = subprocess.run(["curl", "-qsS", "--noproxy", "", "-x", f"http://127.0.0.1:{sub.PORT}",
                                  "--fail", "--max-time", "5", "http://192.0.2.1/test"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.assertEqual(get.returncode, 0)
            self.assertEqual(get.stdout, self.listener.payload)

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

    def test_due_refresh_is_independent(self):
        doc = self.add_two()
        doc["sources"][0]["updated"] = time.time()-25000
        self.listener.responses["/profile?token=local-test"] = b"expired"
        sub.save(doc)
        with patch.object(sub, "download", wraps=sub.download) as fetch:
            self.assertIn("我的",sub.refresh_if_due())
            fetch.assert_called_once_with(self.url)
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
                                   "-x",f"http://127.0.0.1:{sub.PORT}",f"http://{host}/path"],
                                  capture_output=True,check=True)
            return proc.stdout
        connection = HTTPConnection("127.0.0.1",sub.PORT,timeout=5)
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
            self.assertEqual(request(sub.PORT).stdout, b"primary-path")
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
                        res = request(sub.PORT)
                        self.assertNotEqual(res.stdout, b"primary-path")
                        time.sleep(.08)
                    self.assertIn("gemini",signals.pending)
                while control.discover().current == "A" and time.monotonic()-started < 35:
                    time.sleep(.1)
                self.assertEqual(request(sub.PORT).stdout,b"backup-path")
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
            self.assertEqual(request(sub.PORT).stdout, b"backup-path")
            trend = route_tool.read_report("gemini")["trend"]
            self.assertEqual(len(trend),2)
            self.assertIsNone(trend[-1]["seconds"])
            self.assertEqual(trend[-1]["node"],"A")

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


if __name__ == "__main__":
    unittest.main()
