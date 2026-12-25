import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "outputs/ferry"))
import route_tool


NOW = 1_780_000_000


def measurements(seconds, *, tcp=None, age=0):
    rows = [{"ts": NOW - age - gap, "gemini": seconds, "antigravity": seconds}
            for gap in (15, 10, 5)]
    if tcp is not None:
        for row in rows[-2:]:
            row["transport"] = {"flows": 1, "sent": 4000, "retrans": tcp}
    return rows


class ShortlistTests(unittest.TestCase):
    def select(self, hosts, history, preset="gemini", current="current"):
        # Distinct ports on one server name still share an entrance.
        nodes = {n: {"server": host, "port": 1000 + i} for i, (n, host) in enumerate(hosts.items())}
        with patch.object(route_tool.time, "time", return_value=NOW):
            return route_tool.shortlist(history, nodes, current, preset)

    def test_keep_proven_route_and_spread_fast_finalists_across_relays(self):
        hosts = {"current": "alpha", "fast1": "ALPHA.", "fast2": "alpha", "beta": "beta",
                 "gamma": "gamma", "delta": "delta", "proven": "epsilon"}
        history = {n: measurements(i / 10) for i, n in enumerate(hosts, 1)}
        history["proven"] = measurements(1.4, tcp=0)
        result = self.select(hosts, history)
        self.assertEqual(result, ["current", "proven", "beta", "gamma", "delta"])
        for preset in ("claude", "openai"):
            self.assertEqual(self.select(hosts, history, preset), ["current", "fast1", "fast2", "beta", "gamma"])

    def test_multi_source_reserves_cross_source_cross_relay_for_each_preset(self):
        names = ("current","same1","same2","same3","same4","other","alias")
        nodes = {n:{"server":"shared" if n != "other" else "independent"} for n in names}
        owners = {n:("second" if n in ("other","alias") else "first") for n in names}
        history = {n:measurements(2 if n == "other" else .2,tcp=0) for n in names}
        with patch.object(route_tool.time, "time", return_value=NOW):
            for preset in ("gemini","claude","openai"):
                selected = route_tool.shortlist(history, nodes, "current", preset, owners)
                self.assertIn("other",selected)
                self.assertEqual(len(selected),5)
                self.assertEqual(selected[1],"other")

    def test_new_provider_gets_rechecked_before_its_history_is_established(self):
        names = ["current", "one", "two", "three", "four", "five", "new"]
        nodes = {n:{"server":n} for n in names}
        owners = {n:("second" if n == "new" else "first") for n in names}
        history = {n:measurements(.2,tcp=0) for n in names}
        history["new"] = measurements(2)[-1:]
        with patch.object(route_tool.time,"time",return_value=NOW):
            self.assertEqual(route_tool.shortlist(history,nodes,"current","gemini",owners)[1],"new")

    def test_cold_failover_winner_has_a_candidate_from_another_working_source(self):
        names=["failed","a-fast","a-2","a-3","a-4","a-5","b-ok","down-2"]
        nodes={name:{"server":name} for name in names}
        owners={name:("a" if name.startswith("a-") else "b" if name!="down-2" else "c") for name in names}
        history={name:measurements(.3 if name.startswith("a-") else 2) for name in names}
        for n in ("failed","down-2"):
            history[n] = measurements(None)
        with patch.object(route_tool.time,"time",return_value=NOW):
            result=route_tool.shortlist(history,nodes,"failed","gemini",owners)
        self.assertEqual(result[0],"failed")
        self.assertIn("b-ok",result)
        self.assertNotIn("down-2",result)
        self.assertTrue(any(n.startswith("a-") for n in result))

    def test_exploration_rotates_even_for_aliases_of_a_known_relay(self):
        hosts = {"current": "A", "one": "B", "two": "C", "three": "D",
                 "reviewed": "E", "unreviewed": "A", "other": "A"}
        history = {n: measurements(i / 10, tcp=240) for i, n in enumerate(hosts, 1)}
        history["unreviewed"] = measurements(1.5)
        history["other"] = measurements(2)
        self.assertEqual(self.select(hosts, history), ["current", "one", "two", "three", "unreviewed"])
        history["unreviewed"] = measurements(1.5, tcp=240)
        self.assertEqual(self.select(hosts, history)[-1], "other")

    def test_expired_low_samples_and_recent_failures_do_not_displace_healthy_nodes(self):
        hosts = {n: n for n in ("current", "a", "b", "c", "d", "stale", "failed")}
        history = {n: measurements(1) for n in hosts}
        history["stale"] = measurements(.05, tcp=0, age=7200)
        history["failed"] = measurements(.1, tcp=0)
        history["failed"].append({"ts": NOW, "gemini": .1, "antigravity": None})
        self.assertEqual(self.select(hosts, history), ["current", "a", "b", "c", "d"])

    def test_small_or_all_failed_pools_still_return_only_selectable_nodes(self):
        hosts = {str(i): str(i) for i in range(7)}
        history = {n: measurements(None) for n in hosts}
        self.assertEqual(self.select(hosts, history, current="0"), ["0", "1", "2", "3", "4"])
        self.assertEqual(self.select({"1": "x"}, history, current="outside"), ["1"])

    def test_high_retrans_cross_provider_node_backs_off_during_cooldown_and_recovers(self):
        names = ("current", "a1", "a2", "a3", "a4", "a5", "c75s4")
        nodes = {n: {"server": f"srv-{n}"} for n in names}
        owners = {n: ("jms" if n == "c75s4" else "primary") for n in names}
        same_region = {"current", "a1", "a2", "a3", "c75s4"}
        history = {n: measurements(0.3, tcp=0) for n in names}
        # Confirmed consecutive high retransmission (25% > 15%) just reviewed 5s ago.
        history["c75s4"] = measurements(0.3, tcp=1000, age=0)
        with patch.object(route_tool.time, "time", return_value=NOW):
            selected = route_tool.shortlist(history, nodes, "current", "gemini", owners, same_region)
        self.assertNotIn("c75s4", selected)

        # Even when all candidates fall back from promising, cooling high-retrans is still skipped.
        sparse_history = {n: measurements(None) for n in names}
        sparse_history["c75s4"] = measurements(0.3, tcp=1000, age=0)
        with patch.object(route_tool.time, "time", return_value=NOW):
            selected_sparse = route_tool.shortlist(sparse_history, nodes, "current", "gemini", owners, same_region)
        self.assertNotIn("c75s4", selected_sparse)

        # After the 20-minute cooldown elapses, c75s4 becomes eligible again for re-evaluation.
        history["c75s4"] = measurements(0.3, tcp=1000, age=route_tool.HIGH_RETRANS_COOLDOWN + 60)
        with patch.object(route_tool.time, "time", return_value=NOW):
            recovered = route_tool.shortlist(history, nodes, "current", "gemini", owners, same_region)
        self.assertIn("c75s4", recovered)

    def test_cost_mode_prefers_low_multiplier_shortlist_and_standby_with_fallback(self):
        names = ("current", "low1", "low2", "low3", "low4", "fast-x2.0", "fast-x1.8")
        nodes = {n: {"server": f"srv-{n}"} for n in names}
        history = {n: measurements(1.0, tcp=0) for n in names}
        history["fast-x2.0"] = measurements(0.2, tcp=0)
        history["fast-x1.8"] = measurements(0.25, tcp=0)
        with patch.object(route_tool.time, "time", return_value=NOW):
            low_first = route_tool.shortlist(history, nodes, "current", "gemini", cost_mode="prefer_low")
            speed_first = route_tool.shortlist(history, nodes, "current", "gemini", cost_mode="balanced")
        self.assertNotIn("fast-x2.0", low_first)
        self.assertNotIn("fast-x1.8", low_first)
        self.assertIn("fast-x2.0", speed_first)

        # Fallback: when all low-cost candidates are failed, high-cost working nodes still enter shortlist.
        down_hist = dict(history)
        for n in ("low1", "low2", "low3", "low4"):
            down_hist[n] = measurements(None)
        with patch.object(route_tool.time, "time", return_value=NOW):
            fallback = route_tool.shortlist(down_hist, nodes, "current", "gemini", cost_mode="prefer_low")
        self.assertIn("fast-x2.0", fallback)

        # standby_for prefers <= 1x over faster > 1x when cost_mode="prefer_low".
        stats = route_tool.ranking.assess(history, names, NOW)
        diversity = {n: (False, False) for n in names if n != "current"}
        self.assertEqual(
            route_tool.standby_for(stats, diversity, "current", cost_mode="balanced"),
            "fast-x2.0",
        )
        self.assertIn(
            route_tool.standby_for(stats, diversity, "current", cost_mode="prefer_low"),
            {"low1", "low2", "low3", "low4"},
        )
