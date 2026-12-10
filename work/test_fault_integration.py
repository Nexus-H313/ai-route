"""Run model fault checks against a temporary selector and synthetic measurements."""
from datetime import datetime
import unittest
from unittest.mock import patch

import test_ai_targets as harness
import model_faults


routes = harness.routes


class FaultScanTests(unittest.TestCase):
    def setUp(self):
        self.fixture = harness.TargetTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        routes.set_scheduled(True)

    def fault(self, generation=None):
        return self.fixture.scan(fault_generation=generation or routes.selection())

    def seed(self):
        self.fixture.scan(force=True, observe=True)
        self.fixture.calls.clear()

    def test_without_full_history_only_reviews_candidates(self):
        self.fault()
        self.assertEqual(self.fixture.calls, [("gemini", 2, ["A", "B"])])
        self.assertEqual(routes.read_json("state.json")["last_full"], 0)
        self.assertTrue(routes.read_report("gemini")["checked"])

    def test_disabled_schedule_or_changed_target_skips_fault(self):
        generation = routes.selection()
        routes.set_scheduled(False)
        self.fault(generation)
        routes.set_scheduled(True)
        routes.select_preset("claude")
        self.fault(generation)
        self.fault()
        routes.select_preset("gemini")
        self.fault(generation)
        self.assertEqual(self.fixture.calls, [])
        self.fixture.discover.assert_not_called()

    def test_fault_does_not_overlap_scan_or_consume_queued_button(self):
        with routes.scan_lock() as acquired:
            self.assertTrue(acquired)
            self.fault()
        routes.request_full()
        self.fault()
        self.assertTrue(routes.request_pending("gemini"))
        self.fixture.discover.assert_not_called()

    def test_paused_fault_keeps_existing_route_but_measures(self):
        self.seed()
        routes.set_paused(True)
        self.fault()
        self.assertEqual(len(self.fixture.calls), 1)
        self.assertEqual(self.fixture.switches, [])
        self.assertEqual(routes.read_report("gemini")["current"], "A")

    def test_fault_signal_keeps_healthy_primary_until_failures_are_confirmed(self):
        self.fixture.latency["gemini"] = {"A": 0.35, "B": 0.3}
        self.seed()
        self.fault()
        self.assertFalse(self.fixture.switches)
        self.fixture.latency["gemini"]["A"] = None
        self.fault()
        self.assertEqual(self.fixture.switches, [("gemini", "A", "B")])

    def test_switching_service_while_measuring_cancels_fault(self):
        self.seed()
        self.fixture.after_finalists = lambda: routes.select_preset("openai")
        self.fault()
        self.assertEqual(self.fixture.switches, [])
        self.assertEqual(routes.get_preset(), "openai")
        self.assertFalse(routes.read_report("openai"))

    def test_disabling_background_checks_while_measuring_prevents_switch(self):
        self.seed()
        self.fixture.after_finalists = lambda: routes.set_scheduled(False)
        self.fault()
        self.assertEqual(self.fixture.switches, [])

    def test_external_manual_selection_is_respected(self):
        self.seed()
        self.fixture.current = "B"
        self.fixture.latency["gemini"] = {"A": 0.2, "B": 0.22}
        self.fault()
        self.assertEqual(self.fixture.switches, [])
        report = routes.read_report("gemini")
        self.assertGreater(report["manual_until"], report["checked"])
        # If the manually selected route becomes clearly slow, switch to the faster one.
        self.fixture.latency["gemini"] = {"A": 0.2, "B": 6.0}
        self.fault()
        self.assertEqual(self.fixture.switches, [("gemini", "B", "A")])
        self.assertEqual(routes.read_report("gemini")["manual_until"], 0)

    def test_fault_preference_checked_before_and_after_measurement(self):
        self.seed()
        routes.set_preference("fault_checks",False)
        self.fault()
        self.assertFalse(self.fixture.calls)
        routes.set_preference("fault_checks",True)
        self.fixture.after_finalists=lambda: routes.set_preference("fault_checks",False)
        self.fault()
        self.assertEqual(self.fixture.switches,[])

    def test_dial_failure_respects_mode_and_feature_toggle(self):
        with patch.object(routes.subscription,"enabled",return_value=True):
            routes.set_preference("fault_checks",False)
            self.assertFalse(routes.run_scan(scheduled=True,pool_target="claude",dial_fault=True))
            routes.set_preference("fault_checks",True)
            routes.set_scheduled(False)
            self.assertFalse(routes.run_scan(scheduled=True,pool_target="claude",dial_fault=True))
        self.fixture.discover.assert_not_called()

    def test_independent_reviews_follow_configured_cadence(self):
        routes.set_preference("review_seconds",120)
        clock = [1000]
        runs = []
        class Done(Exception):
            pass
        def review(**kwargs):
            self.assertTrue(kwargs["scheduled"])
            key = kwargs["pool_target"]
            runs.append((key,clock[0]))
            routes.save_json(routes.scoped_file("report",key),{"checked":clock[0],"last_full":1000})
        def step(interval):
            clock[0] += interval
            if clock[0] > 1124:
                raise Done
        for key in ("imported-report.json","imported-report-claude.json","imported-report-openai.json"):
            routes.save_json(key,{"checked":1000,"last_full":1000})
        with (patch.object(routes.subscription,"enabled",return_value=True),
              patch.object(routes,"run_scan",side_effect=review),
              patch.object(routes.time,"time",side_effect=lambda:clock[0]),
              patch.object(routes.time,"monotonic",side_effect=lambda:clock[0]),
              patch.object(routes.time,"sleep",step)):
            with self.assertRaises(Done):
                routes.watch_faults()
        self.assertEqual(runs,[("gemini",1120),("claude",1122),("openai",1124)])

    def test_follower_to_report_debounces_app_retries(self):
        log = routes.STATE / "server.log"
        log.touch()
        clock = [0]
        checkpoints = []

        class Done(Exception):
            pass

        def step(_interval):
            checkpoints.append(len(self.fixture.calls))
            index = len(checkpoints)
            if index > 4:
                raise Done
            clock[0] = [2, 4, 122, 124][index - 1]
            stamp = datetime.now().strftime("%m%d %H:%M:%S.%f")
            with log.open("a") as output:
                output.write(f"I{stamp} 123 run.go:308] Run: attempt {index} failed "
                             "(stream reading error: unexpected EOF), retrying in 4s\n")

        with (patch.object(model_faults, "DEFAULT_LOG", log),
              patch.object(routes.time, "sleep", step),
              patch.object(routes.time, "monotonic", side_effect=lambda: clock[0])):
            with self.assertRaises(Done):
                routes.watch_faults()
        self.assertEqual(checkpoints, [0, 1, 1, 2, 2])
        self.assertIn("Antigravity", routes.read_report("gemini")["reason"])

    def test_per_service_check_toggle_skips_background_and_fault_but_allows_manual(self):
        routes.set_preference("review_seconds", 60)
        routes.set_preference("check_gemini", True)
        routes.set_preference("check_claude", False)
        routes.set_preference("check_openai", False)
        clock = [2000]
        runs = []

        class Done(Exception):
            pass

        def review(**kwargs):
            key = kwargs["pool_target"]
            runs.append(key)
            routes.save_json(routes.scoped_file("report", key), {"checked": clock[0], "last_full": 2000})
            return True

        def step(interval):
            clock[0] += interval
            if clock[0] > 2066:
                raise Done

        for key in ("imported-report.json", "imported-report-claude.json", "imported-report-openai.json"):
            routes.save_json(key, {"checked": 2000, "last_full": 2000})
        with (patch.object(routes.subscription, "enabled", return_value=True),
              patch.object(routes, "run_scan", side_effect=review),
              patch.object(routes.time, "time", side_effect=lambda: clock[0]),
              patch.object(routes.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(routes.time, "sleep", step)):
            with self.assertRaises(Done):
                routes.watch_faults()
        self.assertEqual(runs, ["gemini"])

        # Dial fault and automatic core recovery skip disabled claude.
        with patch.object(routes.subscription, "enabled", return_value=True):
            self.assertFalse(routes.run_scan(scheduled=True, pool_target="claude", dial_fault=True))
            with patch.object(routes.core_recovery, "auto_core_enabled", return_value=True), \
                    patch.object(routes.core_recovery, "live_service_ok") as live_ok:
                self.assertFalse(routes.core_recovery.automatic_recovery("claude", ["A"], routine=True))
                live_ok.assert_not_called()

        # Manual full scan for disabled claude still runs normally.
        routes.select_preset("claude")
        self.fixture.scan(force=True, observe=True)
        self.assertTrue(any(call[0] == "claude" for call in self.fixture.calls))

    def test_idle_service_throttles_and_wakes_on_real_connection(self):
        routes.set_preference("review_seconds", 60)
        prefs = routes.preferences()
        now = 5000
        # Gemini has active user traffic; Claude has none; OpenAI only has Ferry's curl liveness probe.
        conn_history = {
            "checked": now,
            "online": True,
            "rows": [
                {"id": "1", "start": "s1", "started": now - 10, "last": now - 5, "active": True,
                 "app": "Antigravity", "group": "Gemini", "host": "daily-cloudcode-pa.googleapis.com"},
                {"id": "2", "start": "s2", "started": now - 10, "last": now - 5, "active": False,
                 "app": "curl", "group": "GPT/Codex", "host": "chatgpt.com"},
            ],
        }
        routes.save_json("recent-connections.json", conn_history)
        self.assertEqual(routes.effective_review_seconds("gemini", prefs, now), 60)
        self.assertEqual(routes.effective_review_seconds("claude", prefs, now), routes.IDLE_REVIEW_SECONDS)
        self.assertEqual(routes.effective_review_seconds("openai", prefs, now), routes.IDLE_REVIEW_SECONDS)

        # In watch_faults, only active gemini runs at +60s; once Claude gets a real connection it wakes immediately.
        clock = [now]
        runs = []

        class Done(Exception):
            pass

        def review(**kwargs):
            key = kwargs["pool_target"]
            runs.append((key, clock[0]))
            routes.save_json(routes.scoped_file("report", key), {"checked": clock[0], "last_full": now})
            return True

        def step(interval):
            clock[0] += interval
            if clock[0] == now + 66:
                conn_history["checked"] = clock[0]
                conn_history["rows"].append({
                    "id": "3", "start": "s3", "started": clock[0], "last": clock[0], "active": True,
                    "app": "Chrome", "group": "Claude", "host": "claude.ai",
                })
                routes.save_json("recent-connections.json", conn_history)
            if clock[0] > now + 70:
                raise Done

        for key in ("imported-report.json", "imported-report-claude.json", "imported-report-openai.json"):
            routes.save_json(key, {"checked": now, "last_full": now})
        with (patch.object(routes.subscription, "enabled", return_value=True),
              patch.object(routes, "run_scan", side_effect=review),
              patch.object(routes.time, "time", side_effect=lambda: clock[0]),
              patch.object(routes.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(routes.time, "sleep", step)):
            with self.assertRaises(Done):
                routes.watch_faults()
        self.assertEqual(runs, [("gemini", now + 60), ("claude", now + 66)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
