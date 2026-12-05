"""Exercise the scan orchestrator using a private state dir and synthetic measurements."""
import contextlib
import io
import pathlib
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "outputs/gemini-route"))
import route_tool as routes


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(routes, "STATE", pathlib.Path(temp)))
        self.stack.enter_context(patch.object(routes.subscription, "directory", return_value=pathlib.Path(temp)/"subscription"))
        self.start_worker = self.stack.enter_context(patch.object(routes, "start_worker"))
        self.extra = self.stack.enter_context(patch.object(routes, "extra_checks"))
        self.discover = self.stack.enter_context(patch.object(routes.control, "discover", side_effect=self.inventory))
        self.systemctl = self.stack.enter_context(patch.object(routes.subprocess, "run"))
        self.stack.enter_context(patch.object(routes.control, "current_choice", side_effect=lambda *_: self.current))
        self.stack.enter_context(patch.object(routes.control, "switch", side_effect=self.switch))
        self.stack.enter_context(patch.object(routes.probe, "measure", side_effect=self.probe))
        self.current = "A"
        # Each target has a distinct expected best route and response pair.
        self.latency = {
            "gemini": {"A": 1.5, "B": .3},
            "openai": {"A": .2, "B": 2.0},
            "claude": {"A": .4, "B": 1.2},
        }
        self.calls = []
        self.switches = []
        self.after_finalists = None

    def inventory(self, *args, **kwargs):
        return types.SimpleNamespace(
            current=self.current, group="shared selector", profile_id="demo",
            nodes={node: {"server": node} for node in ("A", "B")}, skipped={},
            warnings=[], uplink="fake", socket_path="unused", resolve=lambda *_: "127.0.0.1",
        )

    def switch(self, inventory, node):
        self.assertEqual(inventory.current, self.current)
        self.switches.append((routes.get_preset(), self.current, node))
        self.current = node

    def probe(self, nodes, *, preset, rounds, on_result, transport=False, **kwargs):
        self.calls.append((preset, rounds, list(nodes)))
        for _ in range(rounds):
            for name in nodes:
                dt = self.latency[preset][name]
                row = {"preset":preset, "node":name}
                for i,key in enumerate(routes.ENDPOINTS):
                    row[key] = ({"ok":True, "status":200, "seconds":dt+i*.05, "error":""}
                                if dt is not None else {"ok":False, "status":0, "seconds":0, "error":"timeout"})
                on_result(row)
        if transport and self.after_finalists:
            action = self.after_finalists
            self.after_finalists = None
            action()

    def scan(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return routes.run_scan(**kwargs)

    def click_and_scan(self):
        routes.request_full()
        self.scan(wait=True)

    def test_full_scan_publishes_first_node_and_keeps_preview_during_review(self):
        updates = []
        save = routes.save_json
        def capture(name, data):
            if name == "progress.json":
                updates.append(data)
            save(name, data)
        with patch.object(routes, "save_json", side_effect=capture):
            self.click_and_scan()
        first = next(r for r in updates if r.get("done") == 1)
        self.assertTrue(first["full_scan"])
        self.assertEqual(first["line_count"], 2)
        self.assertEqual(len(first["recent"]), 1)
        self.assertEqual(first["recent"][0]["samples"], 1)
        review = next(r for r in updates if r["phase"] == "复核当前与候选线路" and r["done"] == 0)
        self.assertTrue(review["full_scan"])
        self.assertEqual(len(review["recent"]), 2)
        self.assertFalse(routes.progress())

    def test_failed_worker_start_releases_request_for_retry(self):
        self.start_worker.side_effect = OSError()
        with self.assertRaises(OSError):
            routes.request_full("gemini")
        self.assertFalse(routes.request_pending("gemini"))
        self.start_worker.side_effect = None
        routes.request_full("gemini")
        self.assertTrue(routes.request_pending("gemini"))

    def test_manual_request_preempts_background_probe_and_reaches_report(self):
        routes.set_scheduled(True)
        def background(nodes, *, on_result, **kwargs):
            routes.request_full("gemini")
            on_result({})  # No unfinished background sample should be committed.
        with patch.object(routes.subscription, "enabled", return_value=True), patch.object(
                routes.subscription, "refresh_if_due", return_value=""):
            with patch.object(routes.probe, "measure", side_effect=background):
                self.scan(scheduled=True, pool_target="claude")
            self.assertTrue(routes.request_pending("gemini"))
            self.assertFalse(routes.read_report("claude"))
            self.scan(wait=True)
            self.assertFalse(routes.request_pending("gemini"))
            self.assertEqual(len(routes.read_report("gemini")["table"]),2)

    def test_browsing_between_targets_only_reads_cached_reports(self):
        routes.save_json("report-openai.json",{"preset":"openai","checked":1324})
        for name in ("claude","openai","openai","claude","gemini"):
            routes.select_preset(name)
            self.assertEqual(routes.get_preset(),name)
            self.assertFalse(routes.request_pending(name))
        self.assertEqual(routes.read_report("openai")["checked"],1324)
        self.scan(wait=True)
        self.scan(scheduled=True)
        self.discover.assert_not_called()
        self.extra.assert_not_called()
        self.start_worker.assert_not_called()
        self.systemctl.assert_not_called()

    def test_old_report_with_high_retrans_no_longer_ranks_as_eligible(self):
        old = dict(name="A", ready=True, score=0.5, transport_level="high", samples=3)
        other = dict(name="B", ready=True, score=2.0, samples=3)
        routes.save_json("report.json", {"table": [old, other]})
        clean, poor = routes.read_report("gemini")["table"]
        self.assertEqual(clean["name"], "B")
        self.assertFalse(poor["ready"])
        self.assertEqual(routes.row_status(poor), "连续高重传")
        self.assertEqual(routes.row_status(clean), "双端达标")
        self.discover.assert_not_called()

    def test_click_is_queued_for_exact_target_once(self):
        routes.select_preset("openai")
        self.start_worker.assert_not_called()
        routes.request_full()
        self.start_worker.assert_called_once()
        self.assertEqual(routes.read_json("request-full")["selection"],list(routes.selection()))
        self.scan(wait=True)
        self.assertEqual([(n,k) for n,k,_ in self.calls],[("openai",1),("openai",2)])
        self.scan(wait=True)
        self.assertEqual(len(self.calls),2)
        self.assertFalse(routes.request_pending("openai"))
        self.assertTrue(routes.read_report("openai"))

    def test_switch_discards_queued_full_and_single_checks(self):
        routes.select_preset("claude")
        routes.request_full()
        routes.request_claude_checks("B")
        self.assertEqual(self.start_worker.call_count,2)
        routes.select_preset("openai")
        self.assertFalse(routes.request_pending("openai"))
        self.assertFalse((routes.STATE/"request-full").exists())
        self.assertFalse((routes.STATE/"request-claude-check").exists())
        self.assertEqual(self.start_worker.call_count,2)
        self.scan(wait=True)
        self.discover.assert_not_called()
        self.extra.assert_not_called()

    def test_legacy_empty_and_stale_requests_are_discarded(self):
        old = list(routes.selection())
        routes.select_preset("claude")
        routes.select_preset("gemini")
        for contents in ("",None):
            if contents == "":
                (routes.STATE/"request-full").touch()
            else:
                routes.save_json("request-full",{"selection":old})
            self.assertFalse(routes.request_pending("gemini"))
            self.scan(wait=True)
            self.assertFalse((routes.STATE/"request-full").exists())
        self.discover.assert_not_called()
        self.start_worker.assert_not_called()

    def test_button_for_an_outdated_view_cannot_check_another_target(self):
        routes.select_preset("openai")
        with self.assertRaises(RuntimeError):
            routes.request_full("gemini")
        self.assertFalse(routes.request_pending("openai"))
        self.start_worker.assert_not_called()

    def test_scheduled_wake_defers_to_queued_button(self):
        routes.set_scheduled(True)
        routes.select_preset("openai")
        routes.request_full("openai")
        self.scan(scheduled=True)
        self.discover.assert_not_called()
        self.assertTrue(routes.request_pending("openai"))
        self.scan(wait=True)
        self.assertFalse(routes.request_pending("openai"))
        self.assertEqual([n for n,*_ in self.calls],["openai","openai"])

    def test_schedule_is_explicit_and_independent_of_selection_or_worker_wake(self):
        self.assertFalse(routes.scheduled_enabled())
        self.scan(scheduled=True)
        self.discover.assert_not_called()
        routes.set_scheduled(True)
        self.assertTrue(routes.scheduled_enabled())
        self.assertTrue(routes.read_json("schedule.json")["enabled"])
        self.assertIn("enable",self.systemctl.call_args.args[0])
        self.assertIn("--now",self.systemctl.call_args.args[0])
        self.assertIn("gemini-route.timer",self.systemctl.call_args.args[0])
        routes.select_preset("openai")
        self.scan(wait=True)
        self.discover.assert_not_called()
        self.start_worker.assert_not_called()
        self.scan(scheduled=True)
        self.assertTrue(routes.read_report("openai"))
        self.assertEqual(len(self.calls),2)
        routes.set_scheduled(False)
        self.assertFalse(routes.scheduled_enabled())
        self.assertIn("disable",self.systemctl.call_args.args[0])
        self.assertIn("--now",self.systemctl.call_args.args[0])
        self.scan(scheduled=True)
        self.assertEqual(len(self.calls),2)

    def test_default_migrates_without_dropping_old_samples(self):
        self.assertEqual(routes.get_preset(), "gemini")
        routes.save_json("report.json", {"checked":123,"current":"A","table":[]})
        self.assertEqual(routes.read_report("gemini")["checked"], 123)
        self.assertFalse(routes.read_report("openai"))
        self.assertFalse(routes.read_report("claude"))
        now = time.time()
        legacy = routes.sync_history(self.inventory(), now)
        legacy["last_full"] = now
        legacy["history"] = {"A":[{"gemini":3.0,"antigravity":4.0,"ts":now-60}]}
        routes.save_json("state.json",legacy)
        self.scan(force=True, observe=True)
        state = routes.read_json(routes.scoped_file("state","gemini"))
        self.assertEqual(len(state["history"]["A"]),4)
        self.assertEqual(state["history"]["A"][0]["gemini"],3.0)
        self.assertFalse(self.switches)

    def test_separate_reports_and_latency_history_and_inactive_observe(self):
        for preset in ("gemini","openai","claude"):
            self.scan(force=True, preset=preset, observe=True)
        self.assertFalse(self.switches)
        self.assertEqual(routes.get_preset(),"gemini")
        for preset in self.latency:
            report=routes.read_report(preset)
            self.assertEqual(report["preset"],preset)
            rows={r["name"]:r for r in report["table"]}
            state=routes.read_json(routes.scoped_file("state",preset))
            for n,latency in self.latency[preset].items():
                self.assertEqual(rows[n]["samples"],3)
                self.assertAlmostEqual(rows[n]["gemini"],latency)
                self.assertEqual([r["gemini"] for r in state["history"][n]],[latency]*3)

    def test_inactive_observe_preserves_pending_user_request(self):
        routes.select_preset("claude")
        routes.request_full()
        self.assertTrue(routes.request_pending("claude"))
        self.scan(force=True, observe=True, preset="openai")
        self.assertEqual(routes.get_preset(),"claude")
        self.assertTrue(routes.request_pending("claude"))
        self.assertFalse(self.switches)
        self.assertTrue(routes.read_report("openai"))
        self.assertFalse(routes.read_report("claude"))

    def test_old_completed_probe_cannot_switch_after_target_changed(self):
        self.after_finalists=lambda: routes.select_preset("openai")
        self.scan(force=True)
        self.assertEqual(routes.get_preset(),"openai")
        self.assertEqual(self.current,"A")
        self.assertFalse(self.switches)
        self.assertFalse(routes.read_report("gemini"))
        self.assertFalse(routes.request_pending("openai") or routes.read_report("openai"))
        self.scan(wait=True)
        self.assertFalse(routes.read_report("openai"))
        self.start_worker.assert_not_called()

    def test_paused_selection_measures_without_switch(self):
        routes.set_paused(True)
        self.latency["openai"]={"A":2.3,"B":.2}
        routes.select_preset("openai")
        self.click_and_scan()
        self.assertTrue(routes.paused())
        self.assertTrue(routes.read_report("openai"))
        self.assertFalse(routes.request_pending("openai"))
        self.assertFalse(self.switches)

    def test_switch_away_and_back_invalidates_old_result(self):
        def reselect():
            routes.select_preset("openai")
            routes.select_preset("gemini")
        self.after_finalists = reselect
        self.scan(force=True)
        self.assertEqual(routes.get_preset(),"gemini")
        self.assertFalse(routes.request_pending("gemini"))
        self.assertFalse(routes.read_report("gemini"))
        self.assertFalse(self.switches)

    def test_unselected_preset_cannot_apply(self):
        with self.assertRaises(ValueError):
            self.scan(force=True,preset="claude")
        self.assertFalse(self.calls)
        self.assertEqual(routes.get_preset(),"gemini")

    def test_switch_time_crosses_targets_that_share_selector(self):
        self.latency["gemini"]["A"] = None
        self.scan(force=True)
        self.assertEqual(self.switches,[("gemini","A","B")])
        switch_time = routes.read_json("state.json")["last_switch"]
        routes.select_preset("openai")
        self.click_and_scan()
        self.assertEqual(self.current, "B")
        self.assertEqual(len(self.switches), 1)
        self.assertEqual(routes.read_json("state-openai.json")["last_switch"], switch_time)
        self.assertIn("30 分钟最短驻留期", routes.read_report("openai")["reason"])

    def test_failed_switch_stays_visible_until_a_successful_change(self):
        self.latency["gemini"]["A"] = None
        with patch.object(routes.control, "switch", side_effect=routes.control.ControlError("出口超时")):
            self.scan(force=True)
        report = routes.read_json(routes.scoped_file("report", "gemini"))
        self.assertEqual(report["switch_error"], "切换未确认：出口超时")
        self.assertEqual(report["current"], "A")
        target = next(row for row in report["table"] if row["name"] == "B")
        routes.select_node("B", routes.selection(), report["context"], target["signature"])
        updated = routes.read_report("gemini")
        self.assertEqual(updated["current"], "B")
        self.assertFalse(updated["switch_error"])

    def test_pick_from_compatibility_report_validates_then_holds(self):
        self.scan(force=True, observe=True)
        report = routes.read_report("gemini")
        target = next(r for r in report["table"] if r["name"] == "B")
        args = ("B", routes.selection(), report["context"])
        with self.assertRaises(routes.control.ControlError):
            routes.select_node(*args, "outdated")
        self.assertEqual(self.current, "A")
        routes.select_node(*args, target["signature"])
        self.assertEqual(self.current, "B")
        self.assertGreater(routes.read_report("gemini")["manual_until"], time.time())

    def test_protection_and_full_scan_use_saved_durations(self):
        routes.set_preference("full_seconds",7200)
        routes.set_preference("manual_seconds",900)
        routes.set_scheduled(True)
        self.scan(force=True,observe=True)
        state=routes.read_json("state.json")
        state["last_full"]=time.time()-4500
        routes.save_json("state.json",state)
        self.calls.clear()
        self.current="B"
        self.scan(scheduled=True)
        self.assertEqual([rounds for _,rounds,_ in self.calls],[2])
        r=routes.read_report("gemini")
        self.assertAlmostEqual(r["manual_until"]-time.time(),900,delta=3)
        routes.set_preference("full_seconds",1800)
        self.calls.clear()
        self.scan(scheduled=True)
        self.assertEqual([rounds for _,rounds,_ in self.calls],[1,2])
        self.assertEqual(routes.read_report("gemini")["manual_until"],r["manual_until"])
        with self.assertRaises(ValueError):
            routes.set_preference("review_seconds",True)

    def test_manual_selection_held_across_targets(self):
        self.latency["claude"] = {"A": .4, "B": .42}
        self.latency["openai"] = {"A": .2, "B": .22}
        self.scan(force=True, observe=True)
        self.current="B"  # the user changes the real selector outside this program
        routes.select_preset("claude")
        self.click_and_scan()
        report=routes.read_report("claude")
        self.assertGreater(report["manual_until"],time.time()+3500)
        self.assertFalse(self.switches)
        routes.select_preset("openai")
        self.click_and_scan()
        self.assertEqual(report["manual_until"],routes.read_report("openai")["manual_until"])
        self.assertFalse(self.switches)


if __name__=="__main__":
    unittest.main(verbosity=2)
