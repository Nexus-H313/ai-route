import math
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "outputs/gemini-route"))
from ranking import assess, decide


NOW = 1_780_000_000.0


def rows(samples, gap=60, end=NOW):
    return [dict(ts=end - (len(samples) - 1 - i) * gap, gemini=a, antigravity=b)
            for i, (a, b) in enumerate(samples)]


def choose(a, b, **kwargs):
    return decide({"a": rows(a), "b": rows(b)}, ["a", "b"], "a", NOW, **kwargs)


class RankingTests(unittest.TestCase):
    @staticmethod
    def transport_rows(samples, counters):
        measurements = rows(samples)
        for row, counts in zip(measurements, counters):
            if counts is not None:
                row["transport"] = dict(sent=counts[0], retrans=counts[1], flows=counts[2])
        return measurements

    def test_multi_source_stays_on_healthy_route_and_fails_over_to_separate_relay(self):
        history = {"primary":rows([(2,1)]*3), "same-relay":rows([(.2,.1)]*3),
                   "other-relay":rows([(1.3,.8)]*3)}
        paths = {"same-relay":(True,False),"other-relay":(False,False)}
        def run():
            return decide(history, history, "primary", NOW, last_switch=NOW-4000,
                          stable_primary=True, diversity=paths)
        self.assertIsNone(run().target)
        history["primary"] = rows([(2,1),(None,None),(None,None)])
        self.assertEqual(run().target,"other-relay")

    def test_sustained_retrans_with_service_equivalence(self):
        poor = (6000, 1200, 2)
        clean = (3300, 0, 2)
        a = self.transport_rows([(1.0, .40)] * 3, [poor] * 3)
        b = self.transport_rows([(1.05, .44)] * 3, [clean] * 3)
        history = {"a":a,"b":b}
        def run(**kwargs):
            return decide(history, list(history), "a", NOW, **kwargs)
        self.assertEqual(run().target,"b")
        self.assertEqual(run().stats["a"].transport_samples,2)
        self.assertEqual(run().stats["a"].retrans_ratio,.20)
        self.assertEqual(run().stats["a"].score,2.0)
        self.assertFalse(run().stats["a"].ready)
        self.assertTrue(run().stats["a"].service_ready)
        self.assertIsNone(run(last_switch=NOW-120).target)
        # Sustained high TCP retrans overrides manual hold to switch to a clean candidate.
        self.assertEqual(run(manual_until=NOW+3).target, "b")
        history["b"] = self.transport_rows([(1.05, .60)] * 3,[clean] * 3)
        self.assertEqual(run().target, "b")  # TCP recovery, despite a slower cold response.
        history["b"] = self.transport_rows([(5.1, .60)] * 3, [clean] * 3)
        self.assertIsNone(run().target)
        history["b"] = rows([(.89,.36)] * 3)  # Small speed gain; unknown transport.
        self.assertIsNone(run().target)
        history["b"] = rows([(.55,.28)] * 3)  # Known service improvement alone.
        self.assertEqual(run().target,"b")

    def test_service_only_recheck_cannot_make_old_low_retrans_contemporaneous(self):
        a = self.transport_rows([(1.0, .4)] * 3, [(6000, 1200, 2)] * 3)
        b = self.transport_rows([(1.1, .6)] * 3, [(6000, 0, 2)] * 3)
        for row in b:
            row["ts"] -= 30 * 60
        b.append(dict(ts=NOW, gemini=1.1, antigravity=.6))
        result = decide({"a":a,"b":b}, ["a","b"], "a", NOW)
        self.assertEqual(result.stats["b"].transport_level, "low")
        self.assertIsNone(result.target)

    def test_transport_inconclusive_samples(self):
        poor = (6000, 1600, 2)
        clean = (3300, 0, 2)
        base = [(1, .4)] * 3
        b = self.transport_rows(base,[clean] * 3)
        for counters in ([None, None, poor], [None, poor, None], [None, clean, poor],
                         [None, (2200, 1500, 1), (2300, 1950, 1)],
                         [None, poor, (1000, 1600, 2)], [None, poor, (6000, 4000, 0)]):
            a = self.transport_rows(base,counters)
            d = decide({"a":a,"b":b},["a","b"],"a",NOW)
            self.assertIsNone(d.target)
            self.assertIsNone(d.stats["a"].transport_level)
        stale = self.transport_rows(base,[poor]*3)
        stale[0]["ts"] -= 7200
        stale[1]["ts"] -= 7200
        self.assertIsNone(assess({"a":stale},["a"],NOW)["a"].transport_level)

    def test_service_only_scan_keeps_transport_evidence_until_retested(self):
        poor = (8000, 3000, 2)
        a = self.transport_rows([(.5, .2)] * 3, [poor, poor, None])
        def stats():
            return assess({"a": a}, ["a"], NOW)["a"]
        self.assertEqual(stats().transport_level, "high")
        self.assertFalse(stats().ready)
        a[-1]["transport"] = None  # An actual TCP check returned no measurement.
        self.assertIsNone(stats().transport_level)
        self.assertEqual(stats().transport_samples, 1)
        del a[-1]["transport"]
        a[0]["ts"] -= 3600  # Two distant measurements cannot confirm persistence.
        self.assertIsNone(stats().transport_level)

    def test_avoid_high_retrans_candidates_unless_outage(self):
        poor = (8000, 3000, 2)
        a = rows([(2, 1)] * 3)
        b = self.transport_rows([(.4,.2)]*3,[poor]*3)
        self.assertIsNone(decide({"a":a,"b":b},["a","b"],"a",NOW).target)
        a = rows([(None, .3),(.6, None)])
        fallback = decide({"a":a,"b":b},["a","b"],"a",NOW)
        self.assertEqual("b", fallback.target)
        self.assertIn("应急", fallback.reason)
        self.assertFalse(fallback.stats["b"].ready)
        c = rows([(2.8, 1.0)] * 3)
        self.assertEqual("c", decide({"a":a,"b":b,"c":c},["a","b","c"],"a",NOW).target)
        clean = self.transport_rows([(3.2, 1.0)]*3, [(6000, 0, 2)]*3)
        history = {"a":a, "b":b, "c":c, "clean":clean}
        self.assertEqual("clean", decide(history, list(history), "a", NOW).target)

    def test_bootstrap(self):
        self.assertIsNone(choose([(2, 1)] * 3, [(1, .3)]).target)
        self.assertEqual("b", choose([(2, 1)] * 3, [(1, .3)] * 3).target)
        self.assertIsNone(choose([(2, 1)] * 3, [(2.2, .3), (2.1, .3), (.2, .1)]).target)

    def test_varying_performance(self):
        self.assertIsNone(choose([(1, .5)] * 4, [(.2, .3), (.2, .3), (.2, 2.5), (.2, .3)]).target)
        self.assertIsNone(choose([(1, .5)] * 3, [(.9, .7)] * 3).target)
        self.assertIsNone(choose([(.5, .3)] * 3, [(.34, .28)] * 3).target)

    def test_rates_and_tail(self):
        x = assess({"a":rows([(None, .1), (.9, .3), (2.2, None), (None, None)])},["a","unknown"],NOW)
        self.assertEqual(x["a"].samples, 4)
        self.assertEqual(x["a"].success_rate, .25)
        self.assertEqual(x["a"].gemini_rate, .5)
        self.assertEqual(x["a"].antigravity_rate, .5)
        self.assertEqual(x["a"].tail_seconds, 2.2)
        self.assertIsNone(x["unknown"].success_rate)
        self.assertIsNone(x["unknown"].tail_seconds)
        self.assertEqual(x["a"].as_dict()["score"], 8.2)

    def test_outage(self):
        self.assertEqual("b", choose([(None, .3), (.5, None)], [(.8, .3)] * 3, last_switch=NOW-12).target)
        self.assertIsNone(choose([(None, .3), (.5, None)],[(7, .2)] * 3).target)
        self.assertIsNone(choose([(None, .3), (.5, None)],[(None, .3)] * 3).target)
        self.assertIsNone(choose([(None, .3), (.5, None)],[(.5, .3)] * 2).target)
        # Availability and speed optimization override manual hold on failed or
        # clearly slower nodes, while a comparable healthy manual choice stays.
        failover = choose([(None, .3), (.5, None)], [(.5, .3)] * 3, manual_until=NOW + 60)
        self.assertEqual("b", failover.target)
        self.assertIn("优先保障可用", failover.reason)
        faster = choose([(2.0, 1.0)] * 3, [(.4, .2)] * 3, manual_until=NOW + 60)
        self.assertEqual("b", faster.target)
        self.assertIn("手动所选线路偏慢", faster.reason)
        self.assertIsNone(choose([(.5, .3)] * 3, [(.45, .28)] * 3, manual_until=NOW + 60).target)
        # Cross-region switch happens when active route is slow (>2.5s), not when healthy at 1.0s.
        self.assertIsNone(decide({"a": rows([(1.0, .8)] * 3), "b": rows([(.2, .2)] * 3)},
                                 ["a", "b"], "a", NOW, same_region={"a"}).target)
        self.assertEqual("b", decide({"a": rows([(3.0, 2.8)] * 3), "b": rows([(.4, .3)] * 3)},
                                     ["a", "b"], "a", NOW, same_region={"a"}).target)

    def test_reliability_and_dwell(self):
        poor = [(1.1, .3), (None, .3), (1.1, .3), (None, .3), (1.1, .3), (1.1, .3)]
        self.assertEqual("b", choose(poor,[(1.6, .3)] * 4).target)
        self.assertIsNone(choose(poor,[(1.6, .3)] * 4, last_switch=NOW-1799).target)

    def test_unusable_tables(self):
        a = rows([(2.0, .4)] * 3)
        b = rows([(.6, .2)] * 3, end=NOW-3*3600)
        self.assertIsNone(decide({"a":a,"b":b}, ["a","b"], "a", NOW).target)
        self.assertIsNone(decide({"a":a,"b":b}, ["a","b"], "group", NOW).target)
        partial = [{"ts":NOW-i, "gemini":None} for i in range(3)]
        bad = [{"ts":NOW-10, "gemini":math.nan, "antigravity":.2}]
        self.assertEqual(assess({"b":partial+bad}, ["b"], NOW)["b"].samples, 0)
        self.assertEqual(assess({"b":a+a}, ["b"], NOW)["b"].samples, 3)
        self.assertEqual(assess({"b":rows([(.6,.2)]*20)}, ["b"], NOW)["b"].samples, 12)


if __name__ == "__main__":
    unittest.main()
