from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/ferry"))
import platform_ops
import route_tool
import subscription
import subscription_stats as stats


class SubscriptionStatsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        env = patch.dict(os.environ, XDG_STATE_HOME=str(root), LOCALAPPDATA=str(root), APPDATA=str(root))
        env.start()
        self.addCleanup(env.stop)
        state_root = platform_ops.default_state_dir()
        state = patch.object(route_tool, "STATE", state_root)
        state.start()
        self.addCleanup(state.stop)
        self.cat = SimpleNamespace(stamp=1, owners={"node":"one", "other":"two"},
                                   labels={"one":"订阅 A", "two":"订阅 B"}, web="AI-ROUTE-WEB")
        sub_dir = subscription.directory()
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "source.json").write_text("{}", encoding="utf-8")
        self.now = int(datetime.now().replace(hour=12, minute=0, second=0).timestamp())
        self.store = stats.Recorder()
        self.addCleanup(lambda: self.store.close())
        self.store.sync_tests(self.cat, self.now)

    def rows(self, days=7, scope="", now=None):
        values, _ = stats.report(days, scope, self.now if now is None else now)
        return {r["id"]:r for r in values}

    def conn(self, key, chain, up, down, ts):
        return dict(id=key, start=datetime.fromtimestamp(ts).astimezone().isoformat(), chains=chain,
                    upload=up, download=down)

    def test_traffic_survives_restart_and_changing_catalog(self):
        old = self.conn("a", ["node", "AI-ROUTE-GPT"], 3000, 2000, self.now-100)
        self.store.observe([old], self.cat, self.now)
        self.assertEqual(self.rows()["one"]["bytes"], 0)
        old.update(upload=3040, download=2050)
        self.store.observe([old], self.cat, self.now+1)
        self.store.close()
        self.store = stats.Recorder()
        self.cat.owners["node"] = "two"
        new = self.conn("b", ["node","AI-ROUTE","AI-ROUTE-WEB"], 130, 250, self.now+2)
        direct = self.conn("c", ["DIRECT"], 1, 100000, self.now+2)
        self.store.observe([old, new, direct, new], self.cat, self.now+2)
        self.store.observe([old, new, direct], self.cat, self.now+3)
        self.store.observe([], self.cat, self.now+4)
        for ident, expected in (("one",(1,90)), ("two",(1,380))):
            row = self.rows()[ident]
            self.assertEqual((row["connections"], row["bytes"]), expected)
        self.assertEqual(self.rows(scope="openai")["one"]["connections"], 1)
        self.assertEqual(self.rows(scope="gemini")["two"]["bytes"], 0)
        self.assertFalse(self.store.active)

    def test_dual_endpoint_node_and_service_weighting_and_retention(self):
        def sample(ts, ok):
            return dict(ts=ts, gemini=.3, antigravity=.2 if ok else None)
        for s in stats.SERVICES:
            good = s == "gemini"
            history = {"a":[sample(self.now-i, good) for i in range(1, 11)],
                       "b":[sample(self.now-4,False)],
                       "junk":[dict(ts=self.now-5,gemini=.2)],
                       "unowned":[sample(self.now-2,True)]}
            route_tool.save_json(route_tool.scoped_file("state", s),
                                 dict(owners={"a":"one","b":"one","junk":"two"}, history=history))
        self.store.sync_tests(self.cat, self.now)
        self.store.scan_stamps.clear()
        self.store.sync_tests(self.cat, self.now)
        a,b = self.rows()["one"],self.rows()["two"]
        self.assertEqual((a["rounds"],a["nodes"],a["days"],a["eligible"]), (33,2,1,True))
        self.assertAlmostEqual(a["rate"], 1/6)
        self.assertEqual(self.rows(scope="gemini")["one"]["rate"], .5)
        self.assertIsNone(b["rate"])
        self.cat.labels.pop("two")
        self.cat.stamp += 1
        self.store.sync_tests(self.cat, self.now)
        self.assertNotIn("two", self.rows())
        later = self.now + 30*86400
        self.store.sync_tests(self.cat, later)
        self.assertEqual(self.rows(30, now=later)["one"]["rounds"], 0)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM probes").fetchone()[0], 0)

    def test_long_connection_across_calendar_days_counts_bytes_once(self):
        start = int(datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp())-1
        self.store.observe([], self.cat, start-3)
        c = self.conn("test", ["node","AI-ROUTE"], 70, 30, start)
        self.store.observe([c], self.cat, start)
        c["download"] = 130
        self.store.observe([c], self.cat, start+2)
        one = self.rows(1, now=start+2)["one"]
        week = self.rows(7, now=start+2)["one"]
        self.assertEqual((one["connections"],one["bytes"]), (0,100))
        self.assertEqual((week["connections"],week["bytes"]), (1,200))

    def test_app_usage_ranking_attribution_upgrade_scope_and_retention(self):
        # Seed baseline began timestamp.
        self.store.observe([], self.cat, self.now - 10)
        c1 = self.conn("c1", ["node", "AI-ROUTE", "AI-ROUTE-WEB"], 100, 900, self.now)
        c2 = self.conn("c2", ["node", "AI-ROUTE"], 300, 700, self.now)
        c3 = self.conn("c3", ["DIRECT"], 50, 5000, self.now)
        # c1 starts unattributed, then resolves to Chrome on the next tick.
        self.store.observe([c1, c2, c3], self.cat, self.now,
                           app_lookup={(c1["id"], c1["start"]): "未识别",
                                       (c2["id"], c2["start"]): "Antigravity"})
        c1.update(upload=200, download=3900)
        c2.update(upload=500, download=1000)
        self.store.observe([c1, c2], self.cat, self.now + 2,
                           app_lookup={(c1["id"], c1["start"]): "Chrome",
                                       (c2["id"], c2["start"]): "Antigravity"})
        # Restart recorder to verify active_apps survives restart.
        self.store.close()
        self.store = stats.Recorder()
        c1.update(upload=300, download=4900)
        self.store.observe([c1], self.cat, self.now + 4,
                           app_lookup={(c1["id"], c1["start"]): "未识别"})
        self.store.observe([], self.cat, self.now + 6)

        rows, began = stats.app_report(7, "", self.now + 6)
        self.assertIsNotNone(began)
        by_app = {r["app"]: r for r in rows}
        self.assertEqual(set(by_app), {"未识别", "Chrome", "Antigravity"})
        # Chrome got tick 2 (+100 up, +3000 down) + tick 3 (+100 up, +1000 down) = 200 up, 4000 down
        self.assertEqual((by_app["Chrome"]["upload"], by_app["Chrome"]["download"], by_app["Chrome"]["bytes"]),
                         (200, 4000, 4200))
        # Antigravity got tick 1 (300 up, 700 down) + tick 2 (+200 up, +300 down) = 500 up, 1000 down
        self.assertEqual((by_app["Antigravity"]["upload"], by_app["Antigravity"]["download"], by_app["Antigravity"]["connections"]),
                         (500, 1000, 1))
        self.assertAlmostEqual(sum(r["share"] for r in rows), 1.0)

        # Scope filtering: gemini vs ordinary
        gem_rows, _ = stats.app_report(7, "gemini", self.now + 6)
        self.assertEqual([r["app"] for r in gem_rows], ["Antigravity"])
        ord_rows, _ = stats.app_report(7, "ordinary", self.now + 6)
        self.assertEqual({r["app"] for r in ord_rows}, {"未识别", "Chrome"})

        # 30-day retention prunes app_usage as well.
        later = self.now + 31 * 86400
        self.store.sync_tests(self.cat, later)
        pruned, _ = stats.app_report(30, "", later)
        self.assertEqual(pruned, [])
