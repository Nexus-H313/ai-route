import os
import time
from datetime import datetime, timedelta
from unittest.mock import patch
import tempfile
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"outputs/ferry"))
import connection_history
import model_faults
import platform_ops
import targets
import test_ai_targets as harness
routes = harness.routes

class RegionTests(unittest.TestCase):
    def test_public_checks(self):
        ep, api = targets.PRESETS["gemini"].endpoints
        denied="Gemini 目前不支持你所在的地区。敬请期待！"
        def html(body):
            return targets.validate(ep,200,"text/html",f"<title>Gemini</title>{body}".encode())
        self.assertEqual(html(denied), "region-block")
        self.assertEqual(html("<script>"+denied+"</script>登录"),"")
        self.assertEqual(targets.validate(api,400,"application/json",b'{"error":{"message":"User location is not supported for the API use."}}'),"region-block")
        self.assertEqual(targets.validate(api,400,"application/json",b'{"error":{"message":"invalid model"}}'),"http-400")

    def test_logged_error_is_explicit(self):
        line="E1206 23:30:04.374119 123 errorreport.go:282] agent executor error: generating and executing: transport error (InvalidArgument, HTTP 400): User location is not supported for the API use."
        self.assertEqual(model_faults.classify(line),"region-block")
        self.assertEqual(model_faults.classify(line.replace("errorreport.go","run.go")),"region-block")
        self.assertIsNone(model_faults.classify(line.replace("errorreport.go","other.go")))
        self.assertIsNone(model_faults.classify(line.replace("User location is not supported","Invalid input")))

    def test_windows_log_and_process_paths_feed_route_attribution(self):
        f = harness.TargetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.scan(force=True, observe=True)
        now = datetime.now()
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, APPDATA=folder), \
                patch.object(platform_ops, "IS_WINDOWS", True):
            log = platform_ops.default_antigravity_log()
            log.parent.mkdir(parents=True)
            log.touch()
            with patch.object(model_faults.time, "time", return_value=(now-timedelta(seconds=2)).timestamp()):
                tail = model_faults.ModelFaultTail(log)
            line = (f"E{now:%m%d %H:%M:%S.%f} 123 errorreport.go:99] generating and executing: "
                    "transport error (InvalidArgument, HTTP 400): User location is not supported for the API use.")
            with log.open("ab") as file:
                file.write(line.encode() + b"\r")
            self.assertEqual(tail.poll(), [])
            with log.open("ab") as file:
                file.write(b"\n")
            self.assertEqual(tail.poll(), ["region-block"])
            self.assertEqual(tail.poll(), [])
            meta = {"host":"daily-cloudcode-pa.googleapis.com", "network":"tcp", "type":"HTTPS",
                    "processPath":r"C:\Program Files\Antigravity IDE\bin\language_server_windows_x64.exe"}
            app, basis = connection_history.attribution(meta, {})
            self.assertEqual((app, basis), ("Antigravity", "process"))
            self.assertEqual(connection_history.app_name("", "Antigravity.exe"), "Antigravity")
            self.assertNotEqual(connection_history.app_name("", "language_server.exe"), "Antigravity")
        # Use the native file lock on the platform that executes this test.
        stamp = tail.region_time
        routes.save_json("recent-connections.json", {"rows":[{"app":app, "basis":basis,
                         "group":"Gemini", "host":meta["host"], "route":f.current,
                         "started":stamp-1, "last":stamp}]})
        self.assertTrue(routes.record_region_refusal(stamp))
        denied = f.current
        f.scan(force=True)
        self.assertNotEqual(f.current, denied)
        self.assertNotEqual(routes.read_report("gemini").get("standby"), denied)

    def test_accepted_anon_result_cannot_hide_proven_model_refusal(self):
        f=harness.TargetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.scan(force=True,observe=True)
        inv=f.inventory()
        now=time.time()
        state=routes.sync_history(inv,now)
        report=routes.read_report("gemini")
        node=f.current
        row={"app":"Antigravity","basis":"process","host":"daily-cloudcode-pa.googleapis.com",
             "group":"Gemini","started":now-5,"last":now,"route":node}
        def history(rows):routes.save_json("recent-connections.json",{"rows":rows})
        history([dict(row,basis="inferred")])
        self.assertFalse(routes.record_region_refusal(now))
        history([row,dict(row,route="other")])
        self.assertFalse(routes.record_region_refusal(now))
        history([row])
        self.assertTrue(routes.record_region_refusal(now))
        self.assertEqual(routes.region_blocks(state,now),{node})
        self.assertEqual(routes.region_blocks(state,now+3610),set())
        # Both anonymous checks succeed and current route is in its hold.
        f.scan(force=True)
        report=routes.read_report("gemini")
        denied=next(x for x in report["table"] if x["name"]==node)
        self.assertNotEqual(report["current"],node)
        self.assertFalse(denied["ready"])
        self.assertEqual(routes.row_status(denied),"地区受限")
        self.assertNotEqual(report["standby"],node)

    def test_region_block_keeps_same_country_on_single_dirty_ip_and_escapes_after_two(self):
        import ranking
        now = time.time()
        def ok_samples(lat):
            return [
                {"ts": now - 120, "primary": lat, "secondary": lat, "transport": {"retrans": 0, "segs": 100}},
                {"ts": now - 60, "primary": lat, "secondary": lat, "transport": {"retrans": 0, "segs": 100}},
                {"ts": now - 10, "primary": lat, "secondary": lat, "transport": {"retrans": 0, "segs": 100}},
            ]
        # Case 1: Single dirty exit IP in a valid country (e.g. SG-06 blocked while SG-01 works).
        # Stay in SG instead of jumping to JP unnecessarily.
        sg_history = {
            "SG-06": ok_samples(0.20),
            "SG-01": ok_samples(0.35),
            "JP-01": ok_samples(0.18),
        }
        sg_countries = {"SG-06": "SG", "SG-01": "SG", "JP-01": "JP"}
        sg_blocked = {"SG-06"}
        sg_avoid = routes.blocked_region_nodes(sg_countries, sg_blocked)
        self.assertEqual(sg_avoid, set())
        sg_decision = ranking.decide(
            sg_history, ["SG-06", "SG-01", "JP-01"], "SG-06", now,
            same_region=routes.region_peers(sg_countries, "SG-06"),
            blocked=sg_blocked, avoid_region=sg_avoid,
        )
        self.assertEqual(sg_decision.target, "SG-01")

        # Case 2: Multiple nodes in the same country hit region-block (e.g. HK-1 & HK-2).
        # Escape the blocked country directly to SG-1 rather than stepping through HK-3.
        hk_history = {
            "HK-1": ok_samples(0.15),
            "HK-2": ok_samples(0.16),
            "HK-3": ok_samples(0.17),
            "SG-1": ok_samples(0.45),
        }
        hk_countries = {"HK-1": "HK", "HK-2": "HK", "HK-3": "HK", "SG-1": "SG"}
        hk_blocked = {"HK-1", "HK-2"}
        hk_peers = routes.region_peers(hk_countries, "HK-2")
        hk_avoid = routes.blocked_region_nodes(hk_countries, hk_blocked)
        self.assertEqual(hk_avoid, {"HK-1", "HK-2", "HK-3"})

        hk_decision = ranking.decide(
            hk_history, ["HK-1", "HK-2", "HK-3", "SG-1"], "HK-2", now,
            same_region=hk_peers, blocked=hk_blocked, avoid_region=hk_avoid,
        )
        self.assertEqual(hk_decision.target, "SG-1")

        # Case 3: Fallback when only same-country nodes exist still switches away from blocked ones.
        fallback = ranking.decide(
            {k: hk_history[k] for k in ("HK-1", "HK-2", "HK-3")},
            ["HK-1", "HK-2", "HK-3"], "HK-2", now,
            same_region=hk_peers, blocked=hk_blocked, avoid_region=hk_avoid,
        )
        self.assertEqual(fallback.target, "HK-3")

    def test_transparent_takeover_attributes_unknown_bridge_connection_safely(self):
        f = harness.TargetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.scan(force=True, observe=True)
        now = time.time()
        node = f.current
        bridge_row = {
            "app": "未识别", "basis": "unknown", "host": "daily-cloudcode-pa.googleapis.com",
            "group": "Gemini", "started": now - 4, "last": now, "route": node,
        }
        routes.save_json("recent-connections.json", {"rows": [bridge_row]})
        # Without active takeover, unknown basis is rejected.
        with patch.object(routes, "_takeover_covers_antigravity", return_value=False):
            self.assertFalse(routes.record_region_refusal(now))
        # With active takeover covering Antigravity and multiple routes, still refuse to guess.
        routes.save_json("recent-connections.json", {"rows": [bridge_row, dict(bridge_row, route="other")]})
        with patch.object(routes, "_takeover_covers_antigravity", return_value=True):
            self.assertFalse(routes.record_region_refusal(now))
        # With active takeover covering Antigravity and a single unambiguous route, attribute cleanly.
        routes.save_json("recent-connections.json", {"rows": [bridge_row]})
        with patch.object(routes, "_takeover_covers_antigravity", return_value=True):
            self.assertTrue(routes.record_region_refusal(now))

    def test_unsupported_country_blocked_before_latency_ranking(self):
        self.assertFalse(targets.is_country_supported("gemini", "HK"))
        self.assertFalse(targets.is_country_supported("gemini", "CN"))
        self.assertFalse(targets.is_country_supported("claude", "MO"))
        self.assertFalse(targets.is_country_supported("openai", "RU"))
        self.assertTrue(targets.is_country_supported("gemini", "SG"))
        self.assertTrue(targets.is_country_supported("gemini", "JP"))
        self.assertTrue(targets.is_country_supported("gemini", None))

        f = harness.TargetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        # Make current node A ("HK") much faster than B ("SG"), with 100% healthy anonymous probes.
        codes = {"A": "HK", "B": "SG"}
        latencies = {"A": 0.05, "B": 0.55}

        def fake_measure(nodes, *, on_result=None, rounds=1, locate=(), **kw):
            for _ in range(rounds):
                for name in nodes:
                    lat = latencies.get(name, 0.5)
                    row = {"node": name, "gemini": {"ok": True, "seconds": lat},
                           "antigravity": {"ok": True, "seconds": lat},
                           "transport": {"retrans": 0, "segs": 100}}
                    if name in locate and name in codes:
                        row["country"] = codes[name]
                    on_result(row)

        with patch.object(routes.probe, "measure", side_effect=fake_measure), \
                patch.object(routes.time, "time", return_value=1_796_636_000.0):
            f.scan(force=True)
        report = routes.read_report("gemini")
        self.assertEqual(report["current"], "B")
        self.assertNotEqual(report.get("standby"), "A")
        by_name = {r["name"]: r for r in report["table"]}
        self.assertFalse(by_name["A"]["ready"])
        self.assertEqual(by_name["A"]["error"], "region-unsupported")
        self.assertEqual(routes.row_status(by_name["A"]), "不支持地区")

    def test_repeated_model_refusal_escalates_backoff_and_resets_on_new_signature(self):
        f = harness.TargetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.scan(force=True, observe=True)
        node = f.current
        t0 = 1_800_000_000.0

        def emit_refusal(ts):
            routes.save_json("recent-connections.json", {"rows": [{
                "app": "Antigravity", "basis": "process",
                "host": "daily-cloudcode-pa.googleapis.com",
                "group": "Gemini", "started": ts - 2, "last": ts, "route": node,
            }]})
            with patch.object(routes.time, "time", return_value=ts):
                return routes.record_region_refusal(ts)

        # 1st refusal -> 1 hour
        self.assertTrue(emit_refusal(t0))
        rec = routes.read_json(routes.scoped_file("model-region", "gemini"))["routes"][node]
        self.assertEqual(rec["strikes"], 1)
        self.assertEqual(rec["until"], t0 + 3600)

        # Duplicate retry within 120s is deduplicated and does not inflate strikes
        self.assertFalse(emit_refusal(t0 + 15))
        rec = routes.read_json(routes.scoped_file("model-region", "gemini"))["routes"][node]
        self.assertEqual(rec["strikes"], 1)

        # 2nd refusal after 1h expires -> escalates to 6 hours
        t1 = t0 + 3700
        self.assertTrue(emit_refusal(t1))
        rec = routes.read_json(routes.scoped_file("model-region", "gemini"))["routes"][node]
        self.assertEqual(rec["strikes"], 2)
        self.assertEqual(rec["until"], t1 + 6 * 3600)

        # 3rd refusal after 6h expires -> escalates to 24 hours
        t2 = t1 + 6 * 3600 + 100
        self.assertTrue(emit_refusal(t2))
        rec = routes.read_json(routes.scoped_file("model-region", "gemini"))["routes"][node]
        self.assertEqual(rec["strikes"], 3)
        self.assertEqual(rec["until"], t2 + 24 * 3600)

        # Changing node signature resets strike count back to 1
        report_file = routes.scoped_file("report", "gemini")
        report = routes.read_json(report_file)
        for row in report["table"]:
            if row["name"] == node:
                row["signature"] = "new-server-signature"
        routes.save_json(report_file, report)
        t3 = t2 + 300
        self.assertTrue(emit_refusal(t3))
        rec = routes.read_json(routes.scoped_file("model-region", "gemini"))["routes"][node]
        self.assertEqual(rec["strikes"], 1)
        self.assertEqual(rec["until"], t3 + 3600)

    def test_agy_attribution_on_linux_and_windows(self):
        with patch.object(platform_ops, "IS_WINDOWS", False):
            self.assertEqual(connection_history.app_name("/home/alice/.gemini/bin/agy"), "Antigravity")
        with patch.object(platform_ops, "IS_WINDOWS", True):
            self.assertEqual(connection_history.app_name(r"C:\Users\alice\.gemini\bin\agy.exe"), "Antigravity")
            self.assertEqual(platform_ops.win_app_name(r"C:\Users\alice\.gemini\bin\agy.exe"), "Antigravity")

    def test_switch_closes_only_stale_connections_in_switched_group(self):
        import subscription as sub

        inv = sub.Inventory("AI-ROUTE", "TW-02", {"TW-02": {}, "US-03": {}}, {}, "wlo1", "p", "", "gemini", (), Path("."), ())
        conns = {
            "connections": [
                {"id": "c-old-mihomo", "chains": ["TW-02", "AI-ROUTE"]},
                {"id": "c-old-desktop", "chains": ["TW-02", "AI-ROUTE", "AI-ROUTE-DESKTOP"]},
                {"id": "c-old-singbox", "chains": ["AI-ROUTE", "JP-06"]},
                {"id": "c-new-target", "chains": ["US-03", "AI-ROUTE"]},
                {"id": "c-other-gpt", "chains": ["SG-07", "AI-ROUTE-GPT"]},
                {"id": "c-direct", "chains": ["DIRECT"]},
            ]
        }
        deleted = []
        current_seq = iter(["TW-02", "US-03", "TW-02", "US-03"])
        with patch.object(sub, "current", side_effect=lambda _: next(current_seq)), \
                patch.object(sub, "api_put") as mock_put, \
                patch.object(sub, "api_get", return_value=conns), \
                patch.object(sub, "api_delete", side_effect=deleted.append):
            # Routine switch (default close_stale=False) preserves active streams.
            sub.switch(inv, "US-03")
            self.assertEqual(deleted, [])
            # Forced/manual/unhealthy switch (close_stale=True) drops only stale connections in this group.
            sub.switch(inv, "US-03", close_stale=True)
        self.assertEqual(mock_put.call_count, 2)
        self.assertEqual(
            deleted,
            ["/connections/c-old-mihomo", "/connections/c-old-desktop", "/connections/c-old-singbox"],
        )

    def test_user_action_cancels_in_flight_scan_and_releases_lock_promptly(self):
        import socket
        import threading
        import probe
        import storage

        f = harness.TargetTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.scan(force=True, observe=True)
        # Verify cancel tokens strictly change across requests.
        t1 = storage.request_scan_cancel()
        self.assertEqual(storage.cancel_token(), t1)
        t2 = storage.request_scan_cancel()
        self.assertNotEqual(t1, t2)

        # Verify an active scan holding scan_lock aborts promptly when select_node triggers cancellation.
        entered = threading.Event()
        scan_error = []

        def slow_measure(nodes, *, cancelled=None, **kwargs):
            entered.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if cancelled and cancelled():
                    raise probe.ScanCancelled()
                time.sleep(0.02)
            raise AssertionError("scan was not cancelled promptly")

        def run_background():
            try:
                f.scan(force=True)
            except BaseException as exc:
                scan_error.append(exc)

        with patch.object(routes.probe, "measure", side_effect=slow_measure):
            worker = threading.Thread(target=run_background, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(timeout=3))
            inv = f.inventory()
            report = routes.read_report("gemini")
            target = next(r for r in report["table"] if r["name"] != inv.current)
            started = time.monotonic()
            with patch.object(routes.subscription, "require_running"):
                routes.select_node(target["name"], routes.selection(), report["context"], target["signature"])
            elapsed = time.monotonic() - started
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(scan_error, [])
        self.assertLess(elapsed, 2.0)
        self.assertEqual(f.current, target["name"])
        self.assertEqual(routes.read_json("error.json"), {})

        # Verify probe._request kills an in-flight curl against a hanging local port promptly.
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]
        cancel_ev = threading.Event()
        proc_lock = threading.Lock()
        active_procs = set()
        ep = targets.PRESETS["gemini"].endpoints[0]
        curl = platform_ops.curl_bin()

        def trigger_abort():
            time.sleep(0.2)
            cancel_ev.set()
            with proc_lock:
                for p in list(active_procs):
                    try:
                        p.kill()
                    except OSError:
                        pass

        killer = threading.Thread(target=trigger_abort, daemon=True)
        killer.start()
        t0 = time.monotonic()
        with self.assertRaises(probe.ScanCancelled):
            probe._request(curl, port, "tok", ep, 10,
                           cancel_event=cancel_ev, proc_lock=proc_lock, active_procs=active_procs)
        self.assertLess(time.monotonic() - t0, 3.0)
        killer.join(timeout=2)

if __name__=="__main__": unittest.main()
