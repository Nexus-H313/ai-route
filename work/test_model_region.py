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

if __name__=="__main__": unittest.main()
