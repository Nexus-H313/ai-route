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
sys.path.insert(0, str(Path(os.environ.get("AI_ROUTE_TEST_APP", ROOT/"outputs/gemini-route"))))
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
        stack.enter_context(patch.object(route_tool,"STATE",Path(temp)))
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

    def test_detail_button_back_double_click_and_shortcut(self):
        ui=self.ui
        ui.list.set_sort_column_id(0,Gtk.SortType.DESCENDING)
        name="线路 27"
        path=self.select(name)
        ui.tree.scroll_to_cell(path,None,True,.5,0)
        drain(.36)
        offset=ui.scroll.get_vadjustment().get_value()
        sort=ui.list.get_sort_column_id()
        self.assertGreater(offset,50)
        ui.detail_button.clicked()
        drain()
        self.assertEqual(ui.stack.get_visible_child_name(),"details")
        self.assertFalse(ui.check.get_visible())
        self.assertEqual(ui.detail_node,name)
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
        self.select("线路 09")
        ui.detail_button.clicked();drain()
        self.assertEqual(ui.detail_node,"线路 09")
        text=" ".join(x.get_text() for x in descendants(ui.page) if isinstance(x,Gtk.Label))
        self.assertRegex(text,r"暂无|待检测|尚无|尚未")
        self.assertNotIn("100/100",text)
        self.no_probe()
        ui.retest_button.clicked()
        self.wake.assert_called_once_with()
        marker=route_tool.queued_request("request-claude-check")
        self.assertEqual(marker["node"],"线路 09")
        self.assertEqual(marker["selection"],list(route_tool.selection()))
        self.assertFalse((route_tool.STATE/"request-full").exists())
        self.assertFalse(ui.retest_button.get_sensitive())
        ui.back_button.clicked();drain()
        ui.target.set_active_id("openai")
        self.wake.assert_called_once_with()
        self.assertFalse(ui.detail_button.get_visible())
        self.assertFalse((route_tool.STATE/"request-claude-check").exists())
        with patch.object(route_tool.control, "verge_configured", return_value=True):
            ui.check.clicked()
            drain()
        self.assertEqual(self.wake.call_count,2)
        self.assertEqual(route_tool.queued_request("request-full")["selection"],list(route_tool.selection()))
        self.assertEqual(route_tool.get_preset(),"openai")
        self.measure.assert_not_called()
        self.extra.assert_not_called()

    def test_skip_external_switch_and_resize(self):
        ui=self.ui
        self.select("选择组")
        self.assertFalse(ui.detail_button.get_sensitive())
        ui.tree.row_activated(self.select("选择组"),ui.tree.get_column(0))
        self.assertEqual(ui.stack.get_visible_child_name(),"overview")
        for width,height in ((1120,740),(710,550)):
            ui.resize(width,height);drain()
            self.select("线路 13")
            ui.detail_button.clicked();drain()
            self.assertEqual(ui.stack.get_visible_child_name(),"details")
            scrolls=[x for x in descendants(ui.page) if isinstance(x,Gtk.ScrolledWindow) and x.get_mapped()]
            self.assertEqual(len(scrolls),1)
            self.assertGreater(scrolls[0].get_allocated_width(),width*0.75)
            self.assertGreater(scrolls[0].get_allocated_height(),height*0.47)
            ui.back_button.clicked();drain()
        self.select("线路 02")
        ui.detail_button.clicked();drain()
        route_tool.select_preset("gemini");ui.refresh();drain()
        self.assertEqual(ui.stack.get_visible_child_name(),"overview")
        self.assertFalse(ui.detail_button.get_visible())
        self.assertIsNone(ui.detail_node)
        self.no_probe()


if __name__ == "__main__":
    unittest.main(verbosity=2)
