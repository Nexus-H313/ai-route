"""Claude supplementary diagnostics. All network and browser operations are stubbed."""
import contextlib
import io
import os
import pathlib
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "outputs/ferry"))
import claude_checks as env
import route_tool as tool


def result(summary, status="ok"):
    return {"status":status, "summary":summary, "checked":time.time(), "items":[], "note":""}


class ClaudeEnvironmentTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        def stub(obj, name, **kwargs):
            return stack.enter_context(patch.object(obj, name, **kwargs))
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=directory, LOCALAPPDATA=directory, APPDATA=directory))
        stub(tool, "STATE", new=pathlib.Path(directory))
        stub(tool, "start_worker")
        self.inventory = types.SimpleNamespace(
            profile_id="demo", group="shared", uplink="test", current="A", socket_path="/unused",
            warnings=[], skipped={}, resolve=lambda host:host, nodes={"A":{"v":1}, "B":{"v":1}})
        stub(tool.control, "discover",return_value=self.inventory)
        stub(tool.control, "current_choice",return_value="A")
        self.switch = stub(tool.control,"switch")
        self.measure = stub(tool.probe,"measure",side_effect=self.measure_routes)
        stub(tool.probe.shutil,"which", return_value="/unused")
        stub(tool.probe,"_prepare",side_effect=lambda nodes,*a:(nodes,{},{}))
        self.ports = {"A":101, "B":202}
        self.tokens = {"A":"test-A", "B":"test-B"}
        def batches(nodes, _addr, _interface, _binary, run, _reject):
            run({n:(self.ports[n],self.tokens[n],123) for n in nodes})
        self.batches = stub(tool.probe,"_batches",side_effect=batches)
        self.coffee = stub(env.coffee_check,"check",side_effect=lambda p,t:result(f"trace {p}"))
        self.browser = stub(env.browser_check,"check",return_value=result("本机浏览器"))
        def network(port=None,token=None):
            return result(f"网页 {port}" if port is not None else "桌面网络")
        self.network = stub(env.browser_check,"check_network",side_effect=network)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    @staticmethod
    def measure_routes(nodes, *, preset, rounds, on_result, **kwargs):
        for _ in range(rounds):
            for node in nodes:
                metrics=dict(ok=True,status=200,seconds=.5 if node=="A" else 3.,error="")
                on_result({"node":node,"preset":preset,"gemini":metrics,"antigravity":metrics})

    def test_environment_never_changes_route_score_or_other_modes(self):
        self.coffee.side_effect=RuntimeError("private test detail")
        for preset in ("gemini","openai"):
            tool.run_scan(force=True,observe=True,preset=preset)
            self.assertNotIn("claude_checks",tool.read_report(preset))
        self.coffee.assert_not_called()
        self.network.assert_not_called()
        self.browser.assert_not_called()
        tool.run_scan(force=True,observe=True,preset="claude")
        report=tool.read_report("claude")
        rows={r["name"]:r for r in report["table"]}
        diag=report["claude_checks"]
        self.assertEqual({n:r["score"] for n,r in rows.items()},{"A":.5,"B":3.})
        self.assertEqual({n:r["rate"] for n,r in rows.items()},{"A":1.,"B":1.})
        self.assertTrue(all(x["status"]=="unavailable" for x in diag["routes"].values()))
        self.assertNotIn("private test detail",str(diag))
        self.assertNotIn("B",diag["route_pages"])
        self.assertEqual(diag["browser"]["summary"],"本机浏览器")
        self.assertEqual(diag["browser_network"]["summary"],"桌面网络")
        self.switch.assert_not_called()

    def test_pending_single_node_stays_paused_and_cannot_switch(self):
        tool.select_preset("claude")
        tool.set_paused(True)
        tool.request_claude_checks("B")
        self.assertTrue(tool.claude_checks_pending())
        in_flight = []
        def note(port,token):
            in_flight.append(tool.claude_checks_pending())
            return result(f"trace {port}")
        self.coffee.side_effect = note
        tool.run_scan(wait=True)
        self.assertEqual(in_flight,[True])
        self.assertFalse(tool.claude_checks_pending())
        self.assertTrue(tool.paused())
        self.assertFalse(tool.request_pending("claude"))
        self.measure.assert_not_called()
        self.switch.assert_not_called()
        self.coffee.assert_called_once_with(202,"test-B")
        diag=tool.read_report("claude")["claude_checks"]
        self.assertEqual(set(diag["route_pages"]),{"B"})
        self.assertEqual(diag["route_pages"]["B"]["summary"],"网页 202")
        self.assertEqual(diag["browser_network"]["summary"],"桌面网络")

    def test_cancelled_generation_does_not_publish(self):
        tool.select_preset("claude")
        tool.request_claude_checks("B")
        def change_target(port,token):
            tool.select_preset("openai")
            return result("旧目标结果")
        self.coffee.side_effect = change_target
        tool.run_scan(wait=True)
        self.assertFalse(tool.claude_checks_pending())
        self.assertNotIn("claude_checks", tool.read_report("openai"))
        self.assertFalse(tool.read_json("claude-environment.json"))
        self.assertFalse(tool.request_pending("openai"))
        self.switch.assert_not_called()

    def test_cache_invalidation_and_unknown_result(self):
        def collect(previous):
            return env.collect(self.inventory, list(self.inventory.nodes), previous,
                               publish=lambda _:None,stage=lambda *_:None,guard=lambda:None)
        data=collect({})
        self.assertEqual(self.coffee.call_count,2)
        collect(data)
        self.assertEqual(self.coffee.call_count,2)
        self.browser.assert_called_once()
        self.assertEqual(self.network.call_count,2)  # candidate A and the desktop
        self.inventory.nodes["B"]={"v":2}
        self.coffee.side_effect=lambda *_:None
        data=collect(data)
        self.assertEqual(self.coffee.call_count,3)
        self.assertEqual(data["routes"]["B"]["status"],"unavailable")
        self.assertEqual(data["routes"]["A"]["status"],"ok")
        data["routes"]["A"]["checked"]-=env.HOUR+2
        data["browser"]["checked"]-=6*env.HOUR+2
        refreshed=collect(data)
        self.assertEqual(self.coffee.call_count,4)
        self.assertEqual(self.browser.call_count,2)
        self.assertEqual(refreshed["routes"]["A"]["status"],"unavailable")
        self.assertEqual(self.network.call_count,2)

    def test_failed_full_refresh_does_not_relabel_previous_page_as_current(self):
        def detail(previous):
            return env.collect(self.inventory, ["B"], previous,publish=lambda _:None,
                               stage=lambda *_:None,guard=lambda:None,refresh=True,detail=True)
        data=detail({})
        self.assertEqual(data["route_pages"]["B"]["status"],"ok")
        self.batches.side_effect=RuntimeError("example")
        data=detail(data)
        self.assertEqual(data["routes"]["B"]["status"],"unavailable")
        self.assertEqual(data["route_pages"]["B"]["status"],"unavailable")


if __name__=="__main__":
    unittest.main(verbosity=2)
