"""Verify dashboard and first-class management navigation with isolated state."""
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch
import gi
gi.require_version("Gtk","3.0")
from gi.repository import Gio, GLib, Gtk
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"outputs/gemini-route"))
import window
import route_tool as routes
import subscription


def drain():
    end = time.monotonic()+.16
    ctx = GLib.MainContext.default()
    while time.monotonic()<end:
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(.005)


class WorkspaceNavigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Gio.Application.get_default()
        if not isinstance(cls.app, Gtk.Application) or not cls.app.get_is_registered():
            cls.app = Gtk.Application(flags=Gio.ApplicationFlags.NON_UNIQUE)
            cls.app.register(None)
        assert cls.app.get_is_registered()

    def setUp(self):
        st=ExitStack()
        self.addCleanup(st.close)
        temp=st.enter_context(tempfile.TemporaryDirectory())
        st.enter_context(patch.dict(os.environ,XDG_STATE_HOME=temp))
        st.enter_context(patch.object(routes,"STATE",Path(temp)/"gemini-route"))
        self.start=st.enter_context(patch.object(routes,"start_worker"))
        self.apply=st.enter_context(patch.object(routes,"change_source",return_value="更新完成"))
        self.w=window.RouteWindow(self.app)
        st.callback(self.w.destroy)
        self.w.show_all();self.w.refresh();drain()

    def test_three_logos_and_controls_survive_navigation_and_resize(self):
        w=self.w
        for width in (1100,690):
            w.resize(width,655);drain()
            for name in ("home","sources","proxy","settings"):
                w.nav_buttons[name].clicked()
                self.assertEqual(w.stack.get_visible_child_name(),name)
                self.assertFalse(w.check.get_visible())
                for ai in w.target.buttons.values():
                    self.assertTrue(ai.get_child().get_children()[0].get_mapped())
            w.target.buttons["gemini"].clicked()
            self.assertEqual(w.stack.get_visible_child_name(),"overview")
            self.assertTrue(w.scheduled.get_mapped() and w.auto_select.get_mapped())
        self.start.assert_not_called()
        self.apply.assert_not_called()

    def test_home_reads_separate_cached_services_without_scanning(self):
        now = time.time()
        for key in routes.PRESETS:
            routes.save_json(routes.scoped_file("report",key), {"preset":key, "checked":now,
                            "trend":[{"ts":now-5000,"node":"old","seconds":2},
                                     {"ts":now-80,"node":key,"seconds":.32},
                                     {"ts":now-10,"node":key,"seconds":None}],
                            "current":key+" 主线", "standby":key+" 备线", "table":[]})
        self.w.navigate("home")
        drain()
        self.assertTrue(self.w.home.trend.get_mapped())
        self.assertIn("6 次复核", self.w.home.trend_status.get_text())
        for key, (primary, backup, _) in self.w.home.fields.items():
            self.assertEqual(primary.get_text(),key+" 主线")
            self.assertEqual(backup.get_text(),key+" 备线")
        self.w.open_service("openai")
        self.assertEqual(self.w.stack.get_visible_child_name(),"overview")
        self.assertEqual(self.w.target.get_active_id(),"openai")
        self.start.assert_not_called()

    def test_settings_sync_and_persistence_without_triggering_full_scan(self):
        w=self.w
        w.nav_buttons["settings"].clicked()
        panel=w.settings_page
        self.assertFalse((routes.STATE/"preferences.json").exists())
        self.assertFalse(panel.controls["scheduled"].get_active())
        with patch.object(routes.subprocess, "run") as systemctl:
            panel.controls["scheduled"].set_active(True)
            self.assertTrue(w.scheduled.get_active())
            systemctl.assert_called_once()
        panel.controls["fault_checks"].set_active(False)
        panel.controls["auto_select"].set_active(False)
        self.assertFalse(w.auto_select.get_active())
        panel.controls["review_seconds"].set_active_id("120")
        panel.controls["manual_seconds"].set_active_id("900")
        panel.controls["full_seconds"].set_active_id("7200")
        panel.themes["dark"].clicked()
        self.assertEqual(routes.preferences(), {"theme":"dark","fault_checks":False,"review_seconds":120,
                                               "manual_seconds":900,"full_seconds":7200})
        panel.themes["system"].clicked()
        w.navigate("overview"); w.auto_select.set_active(True)
        w.navigate("settings")
        self.assertTrue(panel.controls["auto_select"].get_active())
        self.assertTrue(panel.themes["system"].get_active())
        self.assertEqual(w.stack.get_visible_child_name(),"settings")
        self.start.assert_not_called()

    def test_settings_roll_back_failed_save_and_open_rule_details(self):
        w=self.w
        w.nav_buttons["settings"].clicked()
        with patch.object(routes, "set_preference", side_effect=OSError):
            w.settings_page.controls["review_seconds"].set_active_id("300")
        self.assertEqual(w.settings_page.controls["review_seconds"].get_active_id(),"60")
        self.assertTrue(w.settings_page.notice.get_visible())
        w.settings_page.show_rules()
        d=next(d for d in Gtk.Window.list_toplevels() if isinstance(d,Gtk.Dialog) and d.get_title()=="选线规则")
        d.response(Gtk.ResponseType.CLOSE)
        self.start.assert_not_called()

    def test_select_multiple_clash_sources_without_showing_urls(self):
        catalog=[routes.control.ClashSource("a","我的",True,"https://example.invalid/secret",None),
                 routes.control.ClashSource("b","同事",False,"https://other.invalid/token",None)]
        self.w.open_subscription()
        def select():
            dialog=next(d for d in Gtk.Window.list_toplevels() if isinstance(d,Gtk.Dialog) and d.get_title()=="选择 Clash 订阅")
            box=dialog.get_content_area().get_children()[0].get_child()
            if isinstance(box,Gtk.Viewport):
                box=box.get_child()
            buttons=box.get_children()
            for item in buttons:
                item.set_active(True)
            dialog.response(Gtk.ResponseType.OK)
            return False
        with patch.object(routes.control,"clash_sources",return_value=catalog):
            GLib.idle_add(select)
            self.w.management.from_clash.clicked()
            drain()
        self.apply.assert_called_once_with("import-clash-list",["a","b"],None)

    def test_inline_form_and_per_source_management(self):
        w=self.w;view=w.management
        nodes=[dict(name="A",type="http",server="127.0.0.1",port=8000)]
        src=[dict(id=str(i),url="https://example.invalid/test",label=s,updated=time.time(),prefix=bool(i),nodes=nodes) for i,s in enumerate(("我的","同事"))]
        subscription.save(subscription.pool("0",src))
        w.open_subscription()
        self.assertEqual(len(view.rows.get_children()),3)
        second=view.rows.get_children()[2]
        second.get_children()[1].clicked();drain()
        self.apply.assert_called_once_with("refresh",None,"同事")
        view.link.set_text("https://example.invalid/new")
        view.name.set_text("新来源")
        self.assertFalse(view.link.get_visibility())
        view.add.clicked();drain()
        self.apply.assert_called_with("import","https://example.invalid/new","新来源")
        self.assertEqual(view.link.get_text(),"")
        self.start.assert_not_called()

    def test_copy_launch_disabled_without_running_proxy(self):
        self.w.nav_buttons["proxy"].clicked()
        self.assertFalse(self.w.management.launch.get_sensitive())
        self.assertEqual(self.w.management.address.get_text(),"127.0.0.1:17893")


if __name__ == "__main__":
    unittest.main()
