"""Verify dashboard and first-class management navigation with isolated state."""
import os
import sys
import time
import tempfile
import unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import Mock, patch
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
            for name in ("home","sources","stats","proxy","connections","settings"):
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

    def test_subscription_stats_filters_and_separate_leaders(self):
        import subscription_stats as stats
        sample = [dict(id="a", label="A", connections=1, bytes=10, rounds=30, days=2,
                       nodes=4, rate=.9, eligible=True),
                  dict(id="b", label="B", connections=4, bytes=12, rounds=30, days=2,
                       nodes=5, rate=.7, eligible=True)]
        with patch.object(subscription,"enabled",return_value=True), patch.object(
                stats,"report",return_value=(sample, int(time.time()))) as load:
            self.w.navigate("stats")
            drain()
            view = self.w.stats_view
            self.assertEqual(view.stable.get_text(), "A")
            self.assertEqual(view.used.get_text(), "B")
            view.order.set_active_id("connections")
            self.assertEqual(view.store[0][0], "B")
            view.days.set_active_id("30")
            view.service.set_active_id("openai")
            drain()
            self.assertEqual(load.call_args.args[:2], (30, "openai"))
        self.start.assert_not_called()

    def test_recent_connections_use_local_history_and_filter_by_application(self):
        import connection_history as h
        now = int(time.time())
        data = [dict(id=str(n), start="", started=now-3, last=now-n, app=app, basis=basis,
                     host="service.example", group="Gemini", route="订阅 A · 日本", active=True)
                for n, (app, basis) in enumerate((("Antigravity", "inferred"), ("Chrome", "process")))]
        routes.save_json(h.FILE, dict(checked=now, online=True, rows=data))
        with patch.object(subscription, "api_get", side_effect=AssertionError("UI controller access")):
            self.w.navigate("connections")
            page = self.w.connections_view
            self.assertEqual(len(page.filtered), 2)
            page.search.set_text("antigravity")
            self.assertEqual([r[1] for r in page.filtered], ["Antigravity（推断）"])
            self.assertEqual(page.filtered[0][4], "订阅 A · 日本")
            page.tree.get_selection().select_path(0)
            data[0]["active"] = False
            routes.save_json(h.FILE, dict(checked=now-60, online=True, rows=data))
            page.refresh()
            self.assertEqual(page.filtered[0][5], "已结束")
            self.assertIsNotNone(page.tree.get_selection().get_selected()[1])
            page.search.set_text("Chrome")
            self.assertEqual(page.filtered[0][5], "上次可见")
        self.start.assert_not_called()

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

    def test_trend_tiles_share_scale_and_keep_failed_and_missing_readings_distinct(self):
        self.w.navigate("home")
        home = self.w.home
        now = time.time()
        latest = {"ts":now-5, "node":"当前线路", "seconds":None}
        reports = {
            "gemini":{"trend":[latest, {"ts":now-65, "node":"原线路", "seconds":2.7}]},
            "claude":{"trend":[{"ts":now-2, "seconds":.34}]},
            "openai":{"trend":[{"ts":now-3700, "seconds":22}]},
        }
        home.sync(reports, "", False, False, {}, True)
        drain()
        gemini, claude, gpt = (home.trend.tiles[key] for key in ("gemini", "claude", "openai"))
        self.assertEqual([t.value.get_text() for t in (gemini, claude, gpt)], ["探测失败", "0.34", "暂无复核"])
        self.assertEqual({t.plot.upper for t in (gemini, claude, gpt)}, {3})
        self.assertIn("1 次探测失败", home.trend_scale.get_text())
        tip = Mock()
        self.assertTrue(gemini.plot.tooltip(None, gemini.plot.x(latest["ts"]), 0, False, tip))
        self.assertIn("当前线路", tip.set_text.call_args.args[0])
        self.assertIn("探测失败", tip.set_text.call_args.args[0])
        self.assertFalse(gpt.plot.tooltip(None, 0, 0, True, tip))
        home.set_wide(False)
        self.assertEqual(home.trend.get_orientation(), Gtk.Orientation.VERTICAL)
        home.sync({"gemini":{"trend":[latest]}}, "", False, False, {}, True)
        self.assertNotIn("统一刻度", home.trend_scale.get_text())
        home.sync({}, "", False, False, {}, True)
        self.assertFalse(home.trend.get_visible())
        self.start.assert_not_called()

    def test_scan_button_acknowledges_click_and_displays_first_result(self):
        import threading
        w = self.w
        release = threading.Event()
        w.navigate("overview")
        with patch.object(routes.control, "verge_configured", return_value=True), patch.object(
                routes, "request_full", side_effect=lambda _: release.wait(3)) as request:
            try:
                w.check.clicked()
                self.assertEqual(w.check.get_label(), "正在提交…")
                self.assertFalse(w.check.get_sensitive())
                w.check.clicked()
                w.navigate("home")
                w.navigate("overview")
            finally:
                release.set()
                drain()
            request.assert_called_once_with("gemini")
        job = {"preset":"gemini", "phase":"全量检测", "full_scan":True, "line_count":107, "started":1,
               "done":1, "total":107, "recent":[{"name":"测试线路", "samples":1, "rate":1, "ready":False}]}
        with patch.object(routes, "progress", return_value=job):
            w.refresh()
            self.assertEqual(w.check.get_label(),"全检进行中")
            self.assertEqual(w.mode.get_text(),"检测中")
            self.assertEqual(w.count.get_text(),"共 107 条线路")
            self.assertEqual(w.list[0][0],"测试线路")
            self.assertFalse(w.pick.get_visible())
            job.update(full_scan=False, phase="复核当前与候选线路")
            w.refresh()
            self.assertTrue(w.check.get_sensitive())
            with patch.object(routes, "request_pending", return_value=True):
                w.refresh()
                self.assertFalse(w.check.get_sensitive())
                self.assertEqual(w.check.get_label(),"全检已排队")
        w.refresh()
        self.assertEqual(w.check.get_label(),"开始检测")
        self.assertEqual(len(w.list), 0)

    def test_service_navigation_remains_interactive_while_worker_owns_settings(self):
        w = self.w
        with routes.settings_lock():
            for target in ("openai", "claude"):
                w.open_service(target)
                self.assertEqual(w.target.get_active_id(), target)
                self.assertEqual(w.report_key[0], target)
                self.assertFalse(w.check.is_sensitive())
            w.navigate("sources")
            self.assertEqual(w.stack.get_visible_child_name(), "sources")
            self.assertEqual(routes.get_preset(), "gemini")
        w.refresh()
        self.assertEqual(routes.get_preset(), "claude")
        self.assertTrue(w.check.is_sensitive())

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
        self.assertEqual(routes.preferences(), {"theme":"dark","auto_core":True,"fault_checks":False,"review_seconds":120,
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

    def test_source_rows_show_quota_expiry_and_missing_data_separately(self):
        w, view = self.w, self.w.management
        w.open_subscription()
        unit = 1024**3
        view.set_sources([("套餐","10 条线路",{"upload":unit, "download":unit, "total":4*unit, "expire":0}),
                          ("本地","4 条线路",{})])
        rows = view.rows.get_children()
        first = rows[0].get_children()[0].get_children()
        second = rows[2].get_children()[0].get_children()
        self.assertEqual(first[1].get_text(),"已用 2 GiB · 总额 4 GiB · 剩余 2 GiB")
        self.assertAlmostEqual(first[2].get_fraction(),0.5)
        self.assertIn("长期有效", first[-1].get_text())
        self.assertIn("流量额度未提供", second[1].get_text())
        self.assertIn("有效期未提供", second[-1].get_text())

    def test_refresh_keeps_draft_navigation_and_other_subscription_available(self):
        import threading
        w, view = self.w, self.w.management
        w.open_subscription()
        view.set_sources([("工作","28 条线路",{}), ("备用","5 条线路",{})])
        release = threading.Event()
        self.apply.side_effect = lambda *_: release.wait(5) and "订阅已更新"
        try:
            refresh, remove = view.row_actions["工作"]
            refresh.clicked()
            self.assertFalse(refresh.is_sensitive())
            self.assertFalse(remove.is_sensitive())
            self.assertTrue(view.row_actions["备用"][0].is_sensitive())
            for widget in (view.name, view.link, view.methods, view.file_button):
                self.assertTrue(widget.is_sensitive())
            view.name.set_text("稍后添加")
            view.link.set_text("https://example.invalid/new")
            self.assertTrue(view.add.is_sensitive())
            for page in ("settings","overview","home","sources"):
                w.navigate(page)
                self.assertEqual(w.stack.get_visible_child_name(), page)
            w.change_source("refresh", None, "工作")
            self.apply.assert_called_once()
        finally:
            release.set()
            drain()
        self.assertTrue(refresh.is_sensitive())
        self.assertEqual(view.name.get_text(), "稍后添加")
        self.assertIn("更新", view.feedback.get_text())

    def test_file_qr_and_camera_entries(self):
        view = self.w.management
        self.w.open_subscription()
        view.name.set_text("测试来源")
        with patch.object(Gtk,"FileChooserDialog") as chooser:
            dialog = chooser.return_value
            dialog.run.return_value = Gtk.ResponseType.OK
            for tab,button,action,path in (("file",view.file_button,"import-file","/tmp/config.yml"),
                                           ("qr",view.image_button,"import-qr","/tmp/code.png")):
                view.methods.set_visible_child_name(tab)
                view.name.set_text("测试来源")
                dialog.get_filename.return_value = path
                button.clicked()
                drain()
                self.apply.assert_called_with(action,path,"测试来源")
            dialog.run.return_value = Gtk.ResponseType.CANCEL
            view.image_button.clicked()
            self.assertEqual(self.apply.call_count,2)
        with patch("qr_import.scan_camera", return_value="https://example.invalid/q"):
            view.camera_button.clicked()
            drain()
            self.apply.assert_called_with("import","https://example.invalid/q",None)

    def test_core_controls_use_chosen_service_and_node(self):
        nodes = [dict(name="A",type="http",server="192.0.2.1",port=8000)]
        sources = [dict(id="1",url="https://example.invalid",label="测试",updated=time.time(),prefix=False,nodes=nodes)]
        subscription.save(subscription.pool("1", sources))
        self.w.navigate("proxy")
        view = self.w.management
        self.assertTrue(view.core_compare.get_sensitive())
        self.assertFalse(view.core_use.get_sensitive())
        self.assertFalse(view.core_restore.get_sensitive())
        view.core_preset.set_active_id("openai")
        view.core_node.set_active_id("A")
        with patch.object(routes,"core_operation",return_value="两个内核完成复测") as run:
            view.core_compare.clicked()
            drain()
            run.assert_called_once_with("compare","openai","A")
        self.assertEqual(view.core_result.get_text(),"两个内核完成复测")

    def test_proxy_node_search_is_bounded_and_only_commits_the_chosen_node(self):
        labels = [f"日本-{i:03d}" for i in range(150)] + ["新加坡-"+"很长的名称"*30]
        nodes = [dict(name=n,type="http",server="192.0.2.1",port=8000) for n in labels]
        sources = [dict(id="1",url="https://example.invalid",label="测试",updated=time.time(),prefix=False,nodes=nodes)]
        subscription.save(subscription.pool("1", sources))
        self.w.navigate("proxy")
        picker = self.w.management.core_node
        drain()
        before = picker.get_allocated_width()
        picker.clicked()
        drain()
        self.assertTrue(picker.menu.get_mapped())
        self.assertLess(picker.menu.get_allocated_height(), 350)
        self.assertLess(picker.menu.get_allocated_width(), 360)
        self.assertTrue(picker.search.is_focus())
        picker.search.set_text("不存在")
        self.assertEqual(len(picker.matches), 0)
        self.assertTrue(picker.empty.get_visible())
        self.assertFalse(picker.scroll.get_visible())
        picker.search.set_text("新加坡")
        self.assertTrue(picker.search.is_focus())
        self.assertEqual(len(picker.matches), 1)
        self.assertEqual(picker.get_active_id(), "")
        picker.search.emit("activate")
        drain()
        self.assertFalse(picker.menu.get_mapped())
        self.assertEqual(picker.get_active_id(), labels[-1])
        self.assertEqual(picker.get_allocated_width(), before)
        picker.clicked()
        drain()
        self.assertEqual(picker.search.get_text(), "")
        picker.search.set_text("日本-020")
        picker.search.emit("stop-search")
        drain()
        self.assertEqual(picker.get_active_id(), labels[-1])
        picker.set_nodes(reversed(labels))
        self.assertEqual(picker.get_active_id(), labels[-1])
        picker.set_nodes(labels[:-1])
        self.assertEqual(picker.get_active_id(), "")

    def test_proxy_columns_reflow_and_keep_copy_next_to_address(self):
        self.w.navigate("proxy")
        view = self.w.management
        for width,wide in ((1160, True),(690,False),(1160,True)):
            self.w.resize(width,700)
            drain()
            columns = view.proxy_columns
            left,right = columns.get_children()
            lx,ly = left.translate_coordinates(self.w,0,0)
            rx,ry = right.translate_coordinates(self.w,0,0)
            if wide:
                self.assertEqual(ly,ry)
                self.assertGreater(rx,lx)
            else:
                self.assertEqual(lx,rx)
                self.assertGreater(ry,ly)
            self.assertLessEqual(columns.get_allocated_width(), min(1020,view.proxy_page.get_allocated_width()))
            x,_ = view.address.translate_coordinates(self.w,0,0)
            bx,_ = view.copy.translate_coordinates(self.w,0,0)
            self.assertLessEqual(bx-x-view.address.get_allocated_width(), 16)

    def test_copy_disabled_without_running_proxy(self):
        self.w.nav_buttons["proxy"].clicked()
        self.assertFalse(self.w.management.copy.get_sensitive())
        self.assertEqual(self.w.management.address.get_text(),"127.0.0.1:8899")


if __name__ == "__main__":
    unittest.main()
