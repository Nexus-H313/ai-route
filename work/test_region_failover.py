import time
import unittest
from unittest.mock import patch

import test_ai_targets as harness
from test_route_shortlist import measurements, NOW

routes = harness.routes


class RegionFailoverTests(unittest.TestCase):
    def test_scan_reports_and_applies_same_region_before_faster_foreign_route(self):
        self.check_scan("gemini")

    def test_claude_prefers_its_current_region(self):
        self.check_scan("claude")

    def test_gpt_prefers_its_current_region(self):
        self.check_scan("openai")

    def check_scan(self, preset):
        app = harness.TargetTests()
        app.setUp()
        self.addCleanup(app.doCleanups)
        routes.select_preset(preset)
        inv = app.inventory()
        inv.nodes = {n: {"server": n} for n in ("A", "near", "far", "unlocated")}
        codes = {"A": "JP", "near": "JP", "far": "US", "unlocated": None}
        failed = set()
        lookups = []

        def measure(nodes, *, preset, on_result, rounds, locate, **kwargs):
            lookups.append(set(locate))
            for i in range(rounds):
                for name in nodes:
                    ok = name not in failed
                    metric = {"ok": ok, "seconds": 1 if name in ("A", "near") else .1, "error": "" if ok else "timeout"}
                    result = dict(node=name, preset=preset, gemini=metric, antigravity=metric)
                    if i == 0 and name in locate:
                        result["country"] = codes[name]
                    on_result(result)

        app.discover.side_effect = lambda **_: inv
        with patch.object(routes.probe, "measure", side_effect=measure):
            app.scan(force=True)
            report = routes.read_report(preset)
            self.assertEqual(report["standby"], "near")
            self.assertEqual([row["country"] for row in report["table"][:2]], ["JP", "JP"])
            self.assertFalse(app.switches)
            self.assertEqual(lookups, [set(inv.nodes), set()])
            failed.add("A")
            app.scan(force=True)
            self.assertEqual(app.current, "near")
            self.assertIn("JP → JP", routes.read_report(preset)["reason"])
            self.assertTrue(all(not batch for batch in lookups[1:]))
            inv.current = app.current
            failed.add("near")
            app.scan(force=True)
            self.assertEqual(app.current, "far")

    def test_review_prioritizes_local_and_keeps_one_working_alternative(self):
        names = ["primary", "local1", "local2", "local3", "local4", "foreign1", "foreign2", "failed"]
        nodes = {n: {"server": n} for n in names}
        owners = {n: "provider-1" if n.startswith("local") or n == "primary" else "provider-2" for n in names}
        peers = set(names[:5] + ["failed"])
        history = {n: measurements(1.5 if n in peers else .2, tcp=0) for n in nodes}
        history["failed"] = measurements(None)
        with patch.object(routes.time, "time", return_value=NOW):
            for preset in routes.PRESETS:
                for sources in (owners, None):
                    with self.subTest(preset=preset, imported=bool(sources)):
                        result = routes.shortlist(history, nodes, "primary", preset, sources, peers)
                        self.assertTrue(all(n.startswith("local") for n in result[1:4]))
                        self.assertTrue(result[-1].startswith("foreign"))

    def test_stale_unknown_and_replaced_nodes_cannot_establish_region_match(self):
        now = time.time()
        state = {"regions": {"fresh":{"country":"JP","checked":now}, "unknown":{"attempted":now},
                             "expired":{"country":"JP","checked":now-86400}}}
        codes = routes.fresh_countries(state, now)
        self.assertEqual(routes.region_peers(codes, "unknown"), set())
        self.assertEqual(routes.region_peers(codes, "fresh"), {"fresh"})
        app = harness.TargetTests()
        app.setUp()
        self.addCleanup(app.doCleanups)
        inv = app.inventory()
        original = routes.sync_history(inv, now)
        original.update(regions={"A":{"country":"JP","checked":now}}, history={"A":[]})
        routes.save_json(routes.scoped_file("state","gemini"), original)
        inv.nodes["A"]["server"] = "replacement"
        self.assertEqual(routes.sync_history(inv, now)["regions"], {})
