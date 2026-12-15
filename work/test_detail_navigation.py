"""Exercise Claude detail navigation on a temporary profile with a fake service wake."""
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import gi
gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(os.environ.get("AI_ROUTE_TEST_APP", ROOT/"outputs/ferry"))))
import route_tool
import window


def drain(seconds=0.13):
    end = time.monotonic() + seconds
    ctx = GLib.MainContext.default()
    while time.monotonic() < end:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(.008)


def descendants(widget):
    yield widget
    if isinstance(widget, Gtk.Container):
        for child in widget.get_children():
            yield from descendants(child)


def report(preset):
    rows = [{"name":f"线路 {n:02}", "samples":3, "rate":1.0, "gemini":0.4+n/40,
             "antigravity":0.37, "score":1, "ready":True, "error":""} for n in range(60)]
    return {"preset":preset, "checked":time.time(), "last_full":time.time(), "current":"线路 00",
            "skipped":{"选择组":"策略组"}, "line_count":60, "last_full_count":60,
            "full_ok":60, "table":rows}


class DetailNavigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Gtk.Application(application_id="local.route.IsolatedNavigationQA",
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, XDG_STATE_HOME=temp, LOCALAPPDATA=temp, APPDATA=temp))
        stack.enter_context(patch.object(route_tool,"STATE",Path(temp)))
        stack.enter_context(patch.object(route_tool.control, "verge_configured", return_value=True))
        self.wake = stack.enter_context(patch.object(route_tool,"start_worker"))
        self.measure = stack.enter_context(patch.object(route_tool,"scan_target"))
        self.extra = stack.enter_context(patch.object(route_tool,"extra_checks"))
        for preset in ("gemini","openai","claude"):
            route_tool.save_json(route_tool.scoped_file("report",preset), report(preset))
        route_tool.select_preset("claude")
        self.ui = window.RouteWindow(self.app)
        stack.callback(self.ui.destroy)
        self.ui.show_all()
        self.ui.refresh()
        self.ui.present()
        drain()

    def select(self, name):
        row = next(row for row in self.ui.list if row[0] == name)
        self.ui.tree.set_cursor(row.path)
        return row.path

    def no_probe(self):
        self.wake.assert_not_called()
        self.measure.assert_not_called()
        self.extra.assert_not_called()
        for marker in ("request-full","request-claude-check","progress.json"):
            self.assertFalse((route_tool.STATE/marker).exists(), marker)

    def test_environment_entry_back_double_click_and_shortcut(self):
        ui=self.ui
        ui.list.set_sort_column_id(0,Gtk.SortType.DESCENDING)
        name="线路 27"
        path=self.select(name)
        ui.tree.scroll_to_cell(path,None,True,.5,0)
        drain(.36)
        offset=ui.scroll.get_vadjustment().get_value()
        sort=ui.list.get_sort_column_id()
        self.assertGreater(offset,50)
        ui.environment_button.clicked()
        drain()
        self.assertEqual(ui.stack.get_visible_child_name(),"details")
        self.assertFalse(ui.check.get_visible())
        self.assertEqual(ui.page.node, "线路 00")
        self.assertTrue(ui.retest_button.get_visible())
        for _ in range(3): ui.refresh()
        self.no_probe()
        ui.back_button.clicked()
        drain(.35)
        self.assertEqual(ui.stack.get_visible_child_name(),"overview")
        self.assertEqual(ui.selected_claude_node(),name, (ui.target.get_active_id(),ui.tree.get_cursor()[0],len(ui.list),ui.report_key))
        self.assertEqual(ui.list.get_sort_column_id(),sort)
        self.assertAlmostEqual(ui.scroll.get_vadjustment().get_value(),offset,delta=1)
        ui.tree.row_activated(path,ui.tree.get_column(0))
        drain()
        self.assertEqual(ui.detail_node,name)
        self.assertTrue(ui.lookup_action("back-to-list").get_enabled())
        self.assertIn("<Alt>Left", self.app.get_accels_for_action("win.back-to-list"))
        key=Gdk.Event.new(Gdk.EventType.KEY_PRESS)
        key.keyval=Gdk.KEY_Left
        key.state=Gdk.ModifierType.MOD1_MASK
        key.window=ui.get_window()
        keymap=Gdk.Keymap.get_for_display(ui.get_display())
        found,keys=keymap.get_entries_for_keyval(Gdk.KEY_Left)
        self.assertTrue(found)
        key.hardware_keycode=keys[0].keycode
        key.group=keys[0].group
        self.assertTrue(ui.activate_key(key.key))
        drain(.35)
        self.assertEqual(ui.stack.get_visible_child_name(),"overview")
        self.assertEqual(ui.selected_claude_node(),name, (ui.target.get_active_id(),ui.tree.get_cursor()[0],len(ui.list),ui.report_key))
        self.assertAlmostEqual(ui.scroll.get_vadjustment().get_value(),offset,delta=1)
        self.no_probe()

    def test_empty_route_and_manual_clicks(self):
        ui=self.ui
        path = self.select("线路 09")
        ui.tree.row_activated(path, ui.tree.get_column(0));drain()
        self.assertEqual(ui.detail_node,"线路 09")
        text=" ".join(x.get_text() for x in descendants(ui.page) if isinstance(x,Gtk.Label))
        self.assertRegex(text,r"暂无|待检测|尚无|尚未")
        self.assertNotIn("100/100",text)
        self.no_probe()
        ui.retest_button.clicked()
        self.assertFalse(ui.retest_button.get_sensitive())
        drain()
        self.wake.assert_called_once_with()
        self.assertEqual(ui.retest_button.get_label(), "检测已排队")
        self.assertFalse(ui.detail_notice.get_visible())
        with patch.object(route_tool, "progress", return_value={"kind":"claude-checks", "preset":"claude"}):
            ui.refresh()
            self.assertEqual(ui.retest_button.get_label(), "检测中…")
            self.assertFalse(ui.detail_notice.get_visible())
        marker=route_tool.queued_request("request-claude-check")
        self.assertEqual(marker["node"],"线路 09")
        self.assertEqual(marker["selection"],list(route_tool.selection()))
        self.assertFalse((route_tool.STATE/"request-full").exists())
        self.assertFalse(ui.retest_button.get_sensitive())
        ui.back_button.clicked();drain()
        ui.target.set_active_id("openai")
        self.wake.assert_called_once_with()
        self.assertFalse(ui.environment_button.get_visible())
        self.assertFalse((route_tool.STATE/"request-claude-check").exists())
        with patch.object(route_tool.control, "verge_configured", return_value=True):
            ui.check.clicked()
            drain()
        self.assertEqual(self.wake.call_count,2)
        self.assertEqual(route_tool.queued_request("request-full")["selection"],list(route_tool.selection()))
        self.assertEqual(route_tool.get_preset(),"openai")
        self.measure.assert_not_called()
        self.extra.assert_not_called()

    def test_shared_results_open_without_rankings_and_keep_their_scope(self):
        ui = self.ui
        route_tool.save_json(route_tool.scoped_file("report","claude"), {})
        data = {"browser":{"score":18,"items":[]}, "browser_network":{"score":83,"items":[]}}
        route_tool.save_json(route_tool.environment_file(), data)
        ui.refresh()
        self.assertTrue(ui.environment_button.get_mapped())
        ui.environment_button.clicked()
        self.assertEqual(ui.stack.get_visible_child_name(),"details")
        ui.page.buttons["browser"].clicked()
        self.assertFalse(ui.page.route_name.get_visible())
        self.assertEqual(ui.page.data["browser"]["score"], 18)
        route_tool.save_json(route_tool.scoped_file("report","claude"), report("claude"))
        ui.refresh()
        self.assertEqual(ui.page.scope,"browser")
        self.assertFalse(ui.page.route_name.get_visible())
        ui.page.buttons["desktop"].clicked()
        self.assertEqual(ui.page.data["desktop"]["score"], 83)
        ui.page.buttons["route"].clicked()
        self.assertEqual(ui.page.route_name.get_text(),"线路 00")
        self.assertTrue(ui.page.route_name.get_visible())
        data.update(desktop_choice="线路 09", updated=time.time()+1)
        route_tool.save_json(route_tool.environment_file(), data)
        ui.refresh()
        self.assertEqual(ui.page.route_name.get_text(), "线路 09")
        with patch.object(route_tool.control, "verge_configured", return_value=False):
            ui.refresh()
            self.assertFalse(ui.retest_button.get_sensitive())
        ui.navigate("settings")
        self.assertFalse(ui.retest_button.get_visible())
        self.no_probe()

    def test_scopes_keep_errors_and_readings_visible_and_explain_methods_on_hover(self):
        self.ui.environment_button.clicked()
        page = self.ui.page
        note = "临时浏览器的 DNS 和 WebRTC 流量可能使用其他出口。"
        summary = "检测请求受到限流"
        result = {"status": "partial", "summary": summary, "note": note,
                  "items": [{"label": "地区", "value": "JP"}, {"label": "VPN", "value": "是"}]}
        page.update_results("日本", {"claude_checks": {"route_pages": {"日本": result}, "browser_network": result}})
        for scope in ("route", "desktop", "browser"):
            page.buttons[scope].clicked()
            labels = [w for w in descendants(page.body) if isinstance(w, Gtk.Label) and w.get_mapped()]
            visible = [w.get_text() for w in labels]
            if scope == "browser":
                self.assertEqual(visible, ["暂无检测记录"])
            else:
                self.assertIn("JP", visible)
                self.assertIn("VPN", visible)
                self.assertEqual(visible.count(summary), 1)
                self.assertNotIn(note, visible)
                self.assertTrue(any(w.get_tooltip_text() == note for w in labels))
        with patch.object(route_tool.control, "verge_configured", return_value=False):
            self.ui.refresh()
            self.assertEqual(page.body.get_children()[0].get_text(), "请先添加订阅，再进行环境检测。")
            self.assertFalse(self.ui.retest_button.get_sensitive())
        self.no_probe()

    def test_failed_environment_submission_shows_error_and_can_retry(self):
        ui = self.ui
        ui.environment_button.clicked()
        self.wake.side_effect = OSError("fixture")
        ui.retest_button.clicked()
        drain()
        self.assertTrue(ui.detail_notice.get_visible())
        self.assertIn("未能提交", ui.detail_notice.get_text())
        self.assertTrue(ui.retest_button.get_sensitive())
        self.assertFalse((route_tool.STATE/"request-claude-check").exists())
        self.wake.side_effect = None
        ui.retest_button.clicked()
        drain()
        self.assertIsNone(route_tool.queued_request("request-claude-check")["node"])
        self.assertFalse(ui.detail_notice.get_visible())
        self.assertEqual(ui.retest_button.get_label(), "检测已排队")

    def test_skip_external_switch_and_resize(self):
        ui=self.ui
        self.select("选择组")
        self.assertTrue(ui.environment_button.get_sensitive())
        ui.tree.row_activated(self.select("选择组"),ui.tree.get_column(0))
        self.assertEqual(ui.stack.get_visible_child_name(),"overview")
        for width,height in ((1120,740),(710,550)):
            ui.resize(width,height);drain()
            path = self.select("线路 13")
            ui.tree.row_activated(path,ui.tree.get_column(0));drain()
            self.assertEqual(ui.stack.get_visible_child_name(),"details")
            scrolls=[x for x in descendants(ui.page) if isinstance(x,Gtk.ScrolledWindow) and x.get_mapped()]
            self.assertEqual(len(scrolls),1)
            self.assertGreater(scrolls[0].get_allocated_width(),width*0.75)
            self.assertGreater(scrolls[0].get_allocated_height(),height*0.47)
            ui.back_button.clicked();drain()
        self.select("线路 02")
        ui.environment_button.clicked();drain()
        route_tool.select_preset("gemini");ui.refresh();drain()
        self.assertEqual(ui.stack.get_visible_child_name(),"overview")
        self.assertFalse(ui.environment_button.get_visible())
        self.assertIsNone(ui.detail_node)
        self.no_probe()


if __name__ == "__main__":
    unittest.main(verbosity=2)
