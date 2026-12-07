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

if __name__=="__main__": unittest.main()
