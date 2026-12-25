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
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"outputs/ferry"))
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
        st.enter_context(patch.dict(os.environ,XDG_STATE_HOME=temp,LOCALAPPDATA=temp,APPDATA=temp))
        st.enter_context(patch.object(routes,"STATE",Path(temp)/"ferry"))
        self.runtime = st.enter_context(patch.object(routes.power, "runtime_state", return_value="running"))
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

    def test_window_requires_explicit_power_action(self):
        subscription.write_private("power.json", {"enabled": True})
        self.runtime.return_value = "stopped"

        def switch(on):
            self.runtime.return_value = "running" if on else "stopped"

        with patch.object(subscription, "enabled", return_value=True), patch.object(
                routes.power, "set_running", side_effect=switch) as toggle:
            self.w.navigate("home")
            self.w.hide()
            self.w.present()
            self.w.refresh_visible()
            drain()
            toggle.assert_not_called()
            self.assertEqual(self.w.power_button.get_label(), "启动代理")
            self.w.power_button.clicked()
            drain()
            toggle.assert_called_once_with(True)
            self.assertEqual(self.w.power_button.get_label(), "停止代理")
            self.w.power_button.clicked()
            drain()
            toggle.assert_called_with(False)
            self.assertEqual(self.w.power_button.get_label(), "启动代理")

    def test_hidden_window_tracks_external_changes_and_recovers_unknown_state(self):
        self.w.hide()
        with patch.object(subscription, "enabled", return_value=True), patch.object(routes.power, "set_running") as switch:
            for state, label, sensitive in (("starting", "正在启动…", False), ("running", "停止代理", True),
                                            ("stopping", "正在停止…", False), ("failed", "重试启动代理", True),
                                            ("unknown", "重查代理状态", True)):
                self.runtime.return_value = state
                self.w.refresh_visible()
                drain()
                self.assertEqual(self.w.power_button.get_label(), label)
                self.assertEqual(self.w.power_button.get_sensitive(), sensitive)
            self.runtime.return_value = "stopped"
            self.w.power_button.clicked()
            drain()
            self.assertEqual(self.w.power_button.get_label(), "启动代理")
            switch.assert_not_called()

    def test_failed_stop_can_retry_cleanup_after_core_is_already_off(self):
        attempts = []
        def stop(on):
            attempts.append(on)
            self.runtime.return_value = "stopped"
            if len(attempts) == 1:
                raise RuntimeError("用户会话的代理环境未能同步。")
        with patch.object(subscription, "enabled", return_value=True), patch.object(routes.power, "set_running", side_effect=stop):
            self.w.refresh_visible()
            drain()
            self.w.power_button.clicked()
            drain()
            self.assertEqual(self.w.power_button.get_label(), "启动代理")
            self.assertIn("代理环境", self.w.power_error_dialog.props.secondary_text)
            self.w.power_error_dialog.response(Gtk.ResponseType.APPLY)
            drain()
            self.assertEqual(attempts, [False, False])
            self.assertIsNone(self.w.power_error_dialog)
            self.assertEqual(self.w.power_button.get_label(), "启动代理")

    def test_failed_start_retries_same_action_from_dialog(self):
        self.runtime.return_value = "failed"
        with patch.object(subscription, "enabled", return_value=True), patch.object(routes.power, "set_running") as switch:
            def start(on):
                if switch.call_count == 1:
                    raise RuntimeError("内核启动失败")
                self.runtime.return_value = "running"
            switch.side_effect = start
            self.w.refresh_visible()
            drain()
            self.w.power_button.clicked()
            drain()
            self.assertEqual(self.w.power_button.get_label(), "重试启动代理")
            self.w.power_error_dialog.response(Gtk.ResponseType.APPLY)
            drain()
            self.assertEqual([call.args for call in switch.call_args_list], [(True,), (True,)])
            self.assertEqual(self.w.power_button.get_label(), "停止代理")

    def test_slow_poll_from_before_stop_cannot_overwrite_new_state(self):
        from threading import Event
        entered, release = Event(), Event()
        with patch.object(subscription, "enabled", return_value=True), patch.object(routes.power, "set_running"):
            self.w.refresh_visible()
            drain()
            def delayed_read(_):
                if not entered.is_set():
                    entered.set()
                    release.wait(5)
                    return "running"
                return "stopped"
            self.runtime.side_effect = delayed_read
            try:
                self.w.refresh_visible()
                self.assertTrue(entered.wait(1))
                self.w.power_button.clicked()
                drain()
                self.assertEqual(self.w.power_button.get_label(), "启动代理")
            finally:
                release.set()
                drain()
            self.assertEqual(self.w.power_button.get_label(), "启动代理")

    def test_quit_stops_proxy_before_exiting(self):
        subscription.write_private("power.json", {"enabled": True})
        with patch.object(subscription, "enabled", return_value=True), patch.object(
            routes.power, "set_running", side_effect=lambda on: subscription.write_private("power.json", {"enabled": on})
        ) as switch, patch.object(self.app, "quit") as quit_app:
            self.w.quit_ferry()
            drain()
            switch.assert_called_once_with(False)
            self.assertTrue(subscription.stopped())
            quit_app.assert_called_once_with()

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

            app_sample = [
                dict(app="Chrome", connections=20, upload=1024, download=9 * 1024, bytes=10 * 1024, share=0.8),
                dict(app="Antigravity", connections=5, upload=2048, download=512, bytes=2560, share=0.2),
            ]
            with patch.object(stats, "app_report", return_value=(app_sample, int(time.time()))) as app_load:
                view.mode_tabs["apps"].set_active(True)
                drain()
                self.assertEqual(view.card1_title.get_text(), "流量最高应用")
                self.assertIn("Chrome", view.stable.get_text())
                self.assertEqual(view.app_store[0][0], "Chrome")
                view.app_order.set_active_id("upload")
                self.assertEqual(view.app_store[0][0], "Antigravity")
                view.app_service.set_active_id("ordinary")
                drain()
                self.assertEqual(app_load.call_args.args[:2], (30, "ordinary"))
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

    def test_recent_switches_only_in_settings_with_latest_service_first(self):
        now = int(time.time())
        def labels(widget):
            if isinstance(widget, Gtk.Label):
                yield widget.get_text()
            elif isinstance(widget, Gtk.Container):
                for child in widget.get_children():
                    yield from labels(child)

        self.w.navigate("home")
        self.assertNotIn("最近换线", list(labels(self.w.home.page)))
        self.w.navigate("settings")
        panel = self.w.settings_page
        empty = panel.show_decision()
        self.assertIn("尚无换线记录", list(labels(empty)))
        empty.response(Gtk.ResponseType.CLOSE)
        for key, ts, info in (("openai", now, {"reason": "同地区优先 · 出口地区 JP → JP"}),
                              ("claude", now-300, {}), ("gemini", now-10, {})):
            routes.save_json(routes.scoped_file("report", key), {
                "preset": key, "reason": key+" 本轮决定", "checked": now,
                "last_change": dict(ts=ts, old="线路 A", new="线路 B", by="自动优选", **info)})
        dialog = panel.show_decision()
        self.addCleanup(dialog.destroy)
        contents = list(labels(dialog.get_content_area()))
        self.assertEqual(dialog.get_title(), "最近检测与换线")
        self.assertIn("gemini 本轮决定", contents)
        self.assertEqual([s for s in contents if s.endswith(" · 最近换线")],
                         ["gpt · 最近换线", "gemini · 最近换线", "claude · 最近换线"])
        self.assertIn("同地区优先", contents)
        self.assertIn("JP → JP", contents)
        self.assertEqual(contents.count("线路 A"), 3)
        self.assertEqual(contents.count("线路 B"), 3)
        self.assertEqual(routes.get_preset(), "gemini")
        self.start.assert_not_called()

    def test_settings_dialogs_fit_short_content_and_scroll_long_records(self):
        self.w.resize(690, 550)
        self.w.navigate("settings")
        drain()
        panel = self.w.settings_page
        for open_dialog in (panel.show_rules, panel.show_decision):
            dialog = open_dialog()
            drain()
            scroll = dialog.get_content_area().get_children()[0]
            body = scroll.get_child().get_child()
            natural = body.get_preferred_height_for_width(scroll.get_allocated_width()).natural_height
            self.assertAlmostEqual(scroll.get_allocated_height(), natural, delta=6)
            self.assertTrue(dialog.get_header_bar().get_show_close_button())
            self.assertLessEqual(scroll.get_vadjustment().get_upper(), scroll.get_vadjustment().get_page_size()+1)
            dialog.emit("close")
            drain()
            self.assertFalse(dialog.get_visible())

        long_name = "APAC-" + "abcdefgh01234567" * 10
        for key in routes.PRESETS:
            routes.save_json(routes.scoped_file("report", key), {"checked":2, "last_change":{
                "ts":1, "old":"原节点", "new":long_name, "reason":"保留主线地区，切到已达标的备线。" * 4}})
        dialog = panel.show_decision()
        self.addCleanup(dialog.destroy)
        drain()
        scroll = dialog.get_content_area().get_children()[0]
        vertical, horizontal = scroll.get_vadjustment(), scroll.get_hadjustment()
        self.assertEqual(vertical.get_value(), 0)
        self.assertGreater(vertical.get_upper(), vertical.get_page_size())
        self.assertLess(dialog.get_allocated_height(), self.w.get_allocated_height())
        self.assertLessEqual(horizontal.get_upper(), horizontal.get_page_size()+1)
        body = scroll.get_child().get_child()
        grids = [section.get_children()[-1] for section in body.get_children() if isinstance(section, Gtk.Box)
                 and isinstance(section.get_children()[-1], Gtk.Grid)]
        self.assertEqual(len(grids), 3)
        for grid in grids:
            self.assertEqual(grid.get_child_at(1, 0).get_text(), "原节点")
            new = grid.get_child_at(1, 1)
            self.assertEqual(new.get_text(), long_name)
            self.assertGreater(new.get_layout().get_line_count(), 1)

    def test_overview_shows_results_with_metric_help_on_the_headers(self):
        w = self.w
        policy = "保留当前主线，连续两轮有入口失败时才自动换线"
        for preset, spec in routes.PRESETS.items():
            with self.subTest(preset=preset):
                saved = {"preset":preset, "reason":policy, "current":"日本 01", "manual_until":time.time()+900}
                routes.save_json(routes.scoped_file("report", preset), saved)
                w.open_service(preset)
                w.refresh()
                self.assertEqual(w.current.get_text(), "日本 01")
                self.assertIn("保护至", w.current.get_tooltip_text())
                self.assertFalse(w.notice.get_visible())
                self.assertIn("同一轮", w.tree.get_column(2).get_button().get_tooltip_text())
                for index, endpoint in enumerate(spec.labels, start=3):
                    col = w.tree.get_column(index)
                    self.assertEqual(col.get_title(), endpoint+" P90")
                    self.assertIn("百分位", col.get_button().get_tooltip_text())
                labels = [child.get_text() for child in w.stack.get_child_by_name("overview").get_children()
                          if isinstance(child, Gtk.Label)]
                self.assertNotIn(policy, labels)
                self.assertFalse(any("P90" in label for label in labels))
        # Show actionable errors from both current and pre-upgrade reports.
        for fields in ({"switch_error":"切换未确认：超时","refresh_warning":"订阅 A 更新失败，沿用缓存"},
                       {"reason":"代理连接失败触发复测 · 切换未确认：超时 · 订阅 A 更新失败，沿用缓存"}):
            routes.save_json(routes.scoped_file("report", preset), dict(saved, **fields))
            w.refresh()
            self.assertTrue(w.notice.get_visible())
            self.assertIn("切换未确认：超时",w.notice.get_text())
            self.assertIn("订阅 A 更新失败，沿用缓存",w.notice.get_text())
        self.start.assert_not_called()

    def test_progress_shows_stage_percentage_with_exact_counts_on_hover(self):
        w = self.w
        job = {"preset":"claude", "phase":"全量检测", "done":1, "total":151}
        with patch.object(routes, "progress", return_value=job):
            w.refresh()
            self.assertEqual(w.bar.get_text(), "claude　全量检测　0.7%")
            self.assertAlmostEqual(w.bar.get_fraction(), 1/151)
            self.assertEqual(w.bar.get_tooltip_text(), "本阶段已完成 1 / 151")
            for done, total, value in ((0, 10, "0%"), (1, 2, "50%"), (9999, 10000, ">99.9%"), (2, 2, "100%")):
                job.update(phase="复核当前与候选线路", done=done, total=total)
                w.refresh()
                self.assertTrue(w.bar.get_text().endswith("　" + value))
            job.update(phase="读取代理线路", done=0, total=0)
            w.refresh()
            self.assertEqual(w.bar.get_text(), "claude　读取代理线路")
            self.assertFalse(w.bar.get_has_tooltip())
            job.clear()
            w.refresh()
            self.assertFalse(w.bar.get_visible())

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
        home.sync(reports, "", False, False, {})
        drain()
        gemini, claude, gpt = (home.trend.tiles[key] for key in ("gemini", "claude", "openai"))
        self.assertEqual([t.value.get_text() for t in (gemini, claude, gpt)], ["探测失败", "0.34", "暂无复核"])
        self.assertEqual({t.plot.upper for t in (gemini, claude, gpt)}, {3})
        self.assertIn("1 次探测失败", home.trend_scale.get_text())
        self.assertIn("0–3 秒", home.trend_scale.get_text())
        tip = Mock()
        self.assertTrue(gemini.plot.tooltip(None, gemini.plot.x(latest["ts"]), 0, False, tip))
        self.assertIn("当前线路", tip.set_text.call_args.args[0])
        self.assertIn("探测失败", tip.set_text.call_args.args[0])
        self.assertFalse(gpt.plot.tooltip(None, 0, 0, True, tip))
        home.set_wide(False)
        self.assertEqual(home.trend.get_orientation(), Gtk.Orientation.VERTICAL)
        home.sync({"gemini":{"trend":[latest]}}, "", False, False, {})
        self.assertNotIn("秒", home.trend_scale.get_text())
        home.sync({}, "", False, False, {})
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
            self.assertEqual(w.pass_count.get_text(), "")
            self.assertEqual(w.list[0][0],"测试线路")
            self.assertFalse(w.pick.get_visible())
            job.update(full_scan=False, phase="复核当前与候选线路")
            w.refresh()
            self.assertTrue(w.check.get_sensitive())
            with patch.object(routes, "request_pending", return_value=True):
                w.refresh()
                self.assertFalse(w.check.get_sensitive())
                self.assertEqual(w.check.get_label(),"全检已排队")
                self.assertFalse(w.notice.get_visible())
                routes.save_json("error.json", {"preset":"gemini","ts":10,"message":"代理连接失败"})
                w.refresh()
                self.assertTrue(w.notice.get_visible())
                self.assertIn("代理连接失败", w.notice.get_text())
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
        panel.controls["cost_mode"].set_active_id("low_only")
        panel.controls["check_claude"].set_active(False)
        panel.themes["dark"].clicked()
        self.assertEqual(routes.preferences(), {"theme":"dark","auto_core":True,"fault_checks":False,"review_seconds":120,
                                               "manual_seconds":900,"full_seconds":7200,"cost_mode":"low_only",
                                               "check_gemini":True,"check_claude":False,"check_openai":True})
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
        toggle_box = second.get_children()[1]
        self.assertEqual(toggle_box.get_children()[0].get_text(), "参与选线")
        self.assertIs(toggle_box.get_children()[1], view.row_toggles["同事"])
        second.get_children()[2].clicked();drain()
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
            self.assertEqual(refresh.get_label(), "更新中…")
            self.assertFalse(view.feedback.get_visible())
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

    def test_source_row_toggles_dispatch_disable_and_lock_sole_enabled_source(self):
        import threading
        w, view = self.w, self.w.management
        w.open_subscription()
        view.set_sources([("工作", "28 条线路", {}, True), ("备用", "5 条线路", {}, True), ("第三", "3 条线路", {}, True)])
        self.assertTrue(view.row_toggles["工作"].is_sensitive())
        self.assertTrue(view.row_toggles["备用"].is_sensitive())
        release = threading.Event()
        self.apply.side_effect = lambda *_: release.wait(5) and "已暂停「备用」参与选线"
        try:
            view.row_toggles["备用"].set_active(False)
            # Only the toggled row dims; unrelated rows and add form stay interactive without grey-flashing.
            self.assertFalse(view.row_toggles["备用"].is_sensitive())
            self.assertFalse(view.row_actions["备用"][0].is_sensitive())
            self.assertTrue(view.row_toggles["工作"].is_sensitive())
            self.assertTrue(view.row_actions["工作"][0].is_sensitive())
            self.assertTrue(view.row_actions["第三"][0].is_sensitive())
            self.assertTrue(view.from_clash.is_sensitive())
        finally:
            release.set()
            drain()
        self.apply.assert_called_once_with("disable", None, "备用")
        self.apply.reset_mock()
        view.set_sources([("工作", "28 条线路", {}, True), ("备用", "5 条线路", {}, False)])
        self.assertIn("已手动暂停 1 份", view.summary.get_text())
        # Sole enabled source keeps bright enabled state, and attempting to disable it bounces back with hint.
        self.assertTrue(view.row_toggles["工作"].is_sensitive())
        self.assertTrue(view.row_toggles["备用"].is_sensitive())
        view.row_toggles["工作"].set_active(False)
        self.assertTrue(view.row_toggles["工作"].get_active())
        self.assertIn("至少需要保留一份", view.feedback.get_text())
        self.apply.assert_not_called()

    def test_proxy_decoupled_general_follow_modes_and_node_picker(self):
        from unittest.mock import MagicMock
        w, view = self.w, self.w.management
        desktop = MagicMock(return_value="已更新")
        view.desktop_action = desktop
        options = [
            ("gemini", "跟随 Gemini"),
            ("claude", "跟随 Claude"),
            ("openai", "跟随 GPT / Codex"),
            ("low_cost", "独立低倍率（自动优选）"),
            ("source:s2", "独立订阅：Socks"),
            ("node", "指定单个节点"),
        ]
        view.set_follow_state(options, ["香港 x0.1", "【Socks】S1"], "gemini", True)
        self.assertFalse(view.follow_node_row.get_visible())
        view.follow.set_active_id("low_cost")
        desktop.assert_called_with("follow", "low_cost")
        view.follow.set_active_id("source:s2")
        desktop.assert_called_with("follow", "source:s2")
        view.follow.set_active_id("node")
        self.assertTrue(view.follow_node_row.get_visible())
        desktop.assert_called_with("follow", "node:香港 x0.1")
        view.follow_node.set_active_id("【Socks】S1")
        desktop.assert_called_with("follow", "node:【Socks】S1")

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
        drain()
        view = self.w.management
        self.assertTrue(view.core_compare.get_sensitive())
        self.assertFalse(view.core_use.get_sensitive())
        self.assertFalse(view.core_restore.get_sensitive())
        self.assertFalse(view.reconnect_notice.get_mapped())
        view.core_preset.set_active_id("openai")
        view.core_node.set_active_id("A")
        with patch.object(routes,"core_operation",return_value="两个内核完成复测") as run:
            view.core_compare.clicked()
            drain()
            run.assert_called_once_with("compare","openai","A")
        self.assertEqual(view.core_result.get_text(),"两个内核完成复测")
        routes.save_json("core-compare.json", dict(passed=True, active="mihomo", preset="openai", node="A", checked=time.time()))
        self.w.refresh_management()
        self.assertTrue(view.core_use.is_sensitive())
        self.assertTrue(view.reconnect_notice.get_mapped())
        view.core_preset.set_active_id("claude")
        self.w.refresh_management()
        self.assertFalse(view.reconnect_notice.get_mapped())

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

    def test_takeover_is_visible_without_client_warnings(self):
        self.w.navigate("proxy")
        view = self.w.management
        self.assertTrue(view.takeover.get_mapped())
        self.assertEqual(view.takeover.get_label(), "接管 AI 连接")
        self.assertFalse(view.takeover.is_sensitive())
        view.set_client_issues([dict(app_id="vscode", summary="旧代理端口", wrapper_warning="覆盖")])
        self.assertTrue(view.takeover.get_mapped())
        view.set_client_issues([])
        view.takeover.set_sensitive(True)
        with patch.object(routes, "desktop_operation", return_value="已确认系统接管") as apply:
            view.takeover.clicked()
            drain()
            apply.assert_called_once_with("takeover", None)
        self.assertEqual(view.desktop_feedback.get_text(),"已确认系统接管")

    def test_copy_disabled_without_running_proxy(self):
        self.w.nav_buttons["proxy"].clicked()
        self.assertFalse(self.w.management.copy.get_sensitive())
        self.assertEqual(self.w.management.address.get_text(),"127.0.0.1:8899")


if __name__ == "__main__":
    unittest.main()
