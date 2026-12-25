"""GTK desktop view of the local measurements and switch decisions."""

import subprocess
import threading
from pathlib import Path
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango

from appearance import load_style, set_mode
from detail_view import ClaudeDetailPage
from management_view import ManagementView
from connections_view import ConnectionsView
from subscription_stats_view import SubscriptionStatsView
from home_view import HomeView
from settings_view import SettingsView
import linux_updater
import route_tool
import subscription
import tray
from targets import DEFAULT_PRESET, PRESETS, slot_values
from ui_widgets import (
    APP_NAME,
    TargetSelector,
    brand_pixbuf,
    clock,
    duration,
    error_text,
    icon,
    label,
    styled,
)
from window_actions import WindowActionsMixin


class RouteWindow(WindowActionsMixin, Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title=APP_NAME)
        load_style()
        styled(self, "route-shell")
        self.set_default_size(1120, 740)
        self.set_size_request(650, 470)
        self.action_error = ""
        self.submitting_scans = set()
        self.report_key = None
        self.details = {}
        self.claude_report = {}
        self.detail_node = None
        self.syncing_target = False
        self.pending_target = None
        self.list_position = None
        self.retest_error = ""
        self.retest_submitting = False

        header = styled(Gtk.HeaderBar(title=APP_NAME, show_close_button=True), "route-header")
        self.set_titlebar(header)
        # Keep a single left-aligned title alongside the controls in the titlebar.
        header.set_custom_title(Gtk.Box())
        icon_path = str(Path(__file__).with_name("ferry.png"))
        self.set_icon_from_file(icon_path)
        vector_icon = Gio.FileIcon.new(Gio.File.new_for_path(str(Path(__file__).with_name("ferry.svg"))))
        logo = Gtk.Image.new_from_gicon(vector_icon, Gtk.IconSize.BUTTON)
        logo.set_pixel_size(33)
        self.brand = Gtk.Box(spacing=7)
        self.brand.pack_start(logo, False, False, 0)
        self.brand.pack_start(styled(label(APP_NAME), "route-brand"), False, False, 0)
        header.pack_start(self.brand)
        self.power_busy = False
        self.power_unit = None
        self.power_state = "stopped"
        self.power_read = None
        self.power_error_dialog = None
        self.quit_requested = False
        self.power_button = styled(Gtk.Button(), "route-secondary")
        self.power_button.set_image(icon("system-shutdown-symbolic"))
        self.power_button.set_always_show_image(True)
        self.power_button.set_valign(Gtk.Align.CENTER)
        self.power_button.connect("clicked", self.toggle_power)
        header.pack_end(self.power_button)
        self.back_button = styled(Gtk.Button(label="返回线路列表"),"route-secondary")
        self.back_button.set_image(icon("go-previous-symbolic"))
        self.back_button.set_always_show_image(True)
        self.back_button.set_valign(Gtk.Align.CENTER)
        self.back_button.set_tooltip_text("返回线路列表（Alt+←）")
        self.back_button.connect("clicked", self.back_to_list)
        header.pack_start(self.back_button)
        self.back_button.show_all()
        self.back_button.set_no_show_all(True)
        self.back_button.hide()
        self.check = styled(Gtk.Button(label="开始检测"), "route-primary")
        self.check.set_image(icon("media-playback-start-symbolic"))
        self.check.set_always_show_image(True)
        self.check.set_valign(Gtk.Align.CENTER)
        self.check.connect("clicked", self.start_check)
        header.pack_end(self.check)
        self.retest_button = styled(Gtk.Button(label="重新检测"), "route-primary")
        self.retest_button.set_image(icon("view-refresh-symbolic"))
        self.retest_button.set_always_show_image(True)
        self.retest_button.set_valign(Gtk.Align.CENTER)
        self.retest_button.connect("clicked", self.retest_detail)
        self.retest_button.show_all()
        self.retest_button.set_no_show_all(True)
        self.retest_button.hide()
        header.pack_end(self.retest_button)
        self.scheduled = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.scheduled.get_accessible().set_name("定时检测")
        self.scheduled.set_tooltip_text("定时复核当前与候选，发现 Antigravity 网络错误时提前复测。")
        self.auto_select = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.auto_select.get_accessible().set_name("自动优选")
        self.auto_select.set_tooltip_text("允许检测完成后将新连接切换至优选线路。")
        self.schedule_handler = self.scheduled.connect("notify::active", self.toggle_schedule)
        self.auto_handler = self.auto_select.connect("notify::active", self.toggle_selection)

        shell = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.add(shell)
        self.sourcebar = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6), "route-sidebar")
        rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, border_width=12)
        self.sourcebar.pack_start(rail, True, True, 0)
        shell.pack_start(self.sourcebar, False, False, 0)
        self.nav_labels = []
        def section(name):
            heading = styled(label(name), "route-nav-caption")
            self.nav_labels.append(heading)
            rail.pack_start(heading, False, False, 6)
        self.nav_buttons = {}
        self.settings_update_dot = None
        def nav_button(key, title, glyph):
            item = styled(Gtk.Button(),"route-nav-row")
            contents = Gtk.Box(spacing=11)
            glyph_widget = icon(glyph,Gtk.IconSize.LARGE_TOOLBAR)
            if key == "settings":
                overlay = Gtk.Overlay()
                overlay.add(glyph_widget)
                dot = styled(Gtk.Box(), "update-dot")
                dot.set_halign(Gtk.Align.END)
                dot.set_valign(Gtk.Align.START)
                dot.set_no_show_all(True)
                overlay.add_overlay(dot)
                self.settings_update_dot = dot
                contents.pack_start(overlay,False,False,0)
            else:
                contents.pack_start(glyph_widget,False,False,0)
            contents.pack_start(styled(label(title),"route-nav-name"),False,False,0)
            item.add(contents)
            item.set_tooltip_text(title)
            item.get_accessible().set_name(title)
            item.connect("clicked",lambda _: self.navigate(key))
            rail.pack_start(item,False,False,0)
            self.nav_buttons[key] = item

        nav_button("home","首页","go-home-symbolic")
        section("AI 服务")
        self.target = TargetSelector()
        rail.pack_start(self.target, False, False, 0)
        self.target_handler = self.target.connect("changed", self.change_target)
        for b in self.target.buttons.values():
            b.connect("clicked", self.ai_clicked)
        rail.pack_start(Gtk.Separator(), False, False, 10)
        section("工作区")
        nav_button("sources","订阅管理","folder-remote-symbolic")
        nav_button("stats","订阅统计","utilities-system-monitor-symbolic")
        nav_button("proxy","本地代理","network-wired-symbolic")
        nav_button("connections","最近连接","view-list-symbolic")
        nav_button("settings","设置","emblem-system-symbolic")
        self.rail_mode = styled(label(),"route-kicker")
        self.nav_labels.append(self.rail_mode)
        rail.pack_end(self.rail_mode,False,False,4)
        self.stack = Gtk.Stack()
        self.stack.set_hhomogeneous(False)
        self.stack.set_vhomogeneous(False)
        self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
        shell.pack_start(self.stack, True, True, 0)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, border_width=18)
        overview = body
        self.stack.add_named(overview, "overview")
        self.home = HomeView(self.open_service, self.navigate, brand_pixbuf)
        self.stack.add_named(self.home.page, "home")
        self.management = ManagementView(self.change_source, self.remove_subscription,
                                         self.core_action, self.desktop_action)
        self.stack.add_named(self.management.sources_page, "sources")
        self.stack.add_named(self.management.proxy_page, "proxy")
        self.stats_view = SubscriptionStatsView()
        self.stack.add_named(self.stats_view.page, "stats")
        self.connections_view = ConnectionsView()
        self.stack.add_named(self.connections_view.page, "connections")
        self.settings_page = SettingsView(self)
        self.stack.add_named(self.settings_page.page, "settings")
        self.settings_error = ""
        self.source_stamp = object()
        self.source_id = None
        toolbar = Gtk.Box(spacing=12)
        self.page_title = styled(label(),"route-page-title")
        toolbar.pack_start(self.page_title,True,True,0)
        self.mode = styled(label(), "route-chip")
        toolbar.pack_end(self.mode,False,False,0)
        self.environment_button = styled(Gtk.Button(label="环境检测"), "route-secondary")
        self.environment_button.set_tooltip_text("查看 Claude 线路出口、桌面网络和本机浏览器的检测结果")
        self.environment_button.set_valign(Gtk.Align.CENTER)
        self.environment_button.connect("clicked", self.open_environment)
        self.environment_button.set_no_show_all(True)
        toolbar.pack_end(self.environment_button, False, False, 0)
        body.pack_start(toolbar,False,False,0)
        self.connect("size-allocate",self.reflow)

        summary = Gtk.Box(spacing=12)
        for title, key, glyph in (("当前主线","primary","network-transmit-receive-symbolic"),
                                  ("备用线路","backup","network-workgroup-symbolic")):
            panel = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=9), "panel-pad")
            panel.set_hexpand(True)
            top = Gtk.Box(spacing=8)
            top.pack_start(icon(glyph),False,False,0)
            caption = styled(label(title),"route-kicker")
            top.pack_start(caption,True,True,0)
            panel.pack_start(top,False,False,0)
            value = styled(label(),"route-hero-title" if key=="primary" else "route-standby-title")
            value.set_line_wrap(False)
            value.set_ellipsize(Pango.EllipsizeMode.END)
            value.set_width_chars(8)
            panel.pack_start(value,True,True,0)
            if key == "primary":
                self.node_caption = caption
                self.current = value
            else:
                self.backup = value
            summary.pack_start(panel,True,True,0)
        summary.set_homogeneous(True)
        body.pack_start(summary,False,False,0)
        controls = styled(Gtk.Box(spacing=12),"route-controls")
        for title, switch in (("定时检测", self.scheduled), ("自动优选", self.auto_select)):
            controls.pack_start(label(title),False,False,0)
            controls.pack_start(switch,False,False,0)
        self.pass_count = styled(label(),"route-kicker")
        self.last_check = styled(label(),"route-kicker")
        controls.pack_end(self.last_check,False,False,0)
        body.pack_start(controls,False,False,0)
        self.notice = styled(label(""), "route-warning")
        self.notice.set_no_show_all(True)
        body.pack_start(self.notice, False, False, 0)
        self.bar = styled(Gtk.ProgressBar(show_text=True), "route-progress")
        self.bar.set_no_show_all(True)
        body.pack_start(self.bar, False, False, 0)

        ranking_box = styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL), "route-card")
        body.pack_start(ranking_box, True, True, 0)
        ranking_header = styled(Gtk.Box(spacing=8), "route-section-head")
        self.ranking_title = styled(label("线路排名"), "route-title")
        ranking_header.pack_start(self.ranking_title, False, False, 0)
        ranking_header.pack_start(self.pass_count, True, True, 4)
        self.count = styled(label(), "route-kicker")
        self.pick = styled(Gtk.Button(label="使用所选线路"), "route-secondary")
        self.pick.set_no_show_all(True)
        self.pick.set_tooltip_text("手动选用订阅节点，新连接将走该线路。自动优选会在设置的保护期内保留此选择。")
        self.pick.connect("clicked", self.pick_route)
        self.pick_busy = False
        self.pick_rows = {}
        self.pick_context = None
        ranking_header.pack_end(self.pick, False, False, 4)
        ranking_header.pack_end(self.count, False, False, 4)
        ranking_box.pack_start(ranking_header, False, False, 0)
        self.list = Gtk.ListStore(str, str, str, str, str, str, float, float, float, int, str)
        self.tree = styled(Gtk.TreeView(model=self.list), "route-table")
        self.tree.set_fixed_height_mode(False)
        self.tree.set_activate_on_single_click(False)
        self.tree.set_search_column(0)
        self.tree.connect("row-activated", self.activate_row)
        self.tree.set_tooltip_column(10)
        for index, (title, sort_id) in enumerate((
                ("线路", 0), ("上次评估", 1), ("双端成功率", 6), ("", 7),
                ("", 8), ("轮数", 9))):
            renderer = Gtk.CellRendererText()
            renderer.set_property("ypad", 7)
            renderer.set_property("xpad", 8)
            if index == 0:
                renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            if index >= 2:
                renderer.set_property("xalign", 1.0)
            col = Gtk.TreeViewColumn(title, renderer, text=index)
            col.set_sort_column_id(sort_id)
            if index == 0:
                col.set_expand(True)
                col.set_min_width(115)
            self.tree.append_column(col)
            if index == 2:
                col.get_button().set_tooltip_text("同一轮中两个入口都成功的轮次占比")
            elif index in (3, 4):
                col.get_button().set_tooltip_text("该入口成功请求耗时的第 90 百分位")
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_min_content_height(100)
        self.scroll.add(self.tree)
        ranking_box.pack_start(self.scroll, True, True, 0)
        self.detail = styled(label(muted=True), "route-note")
        self.detail.set_no_show_all(True)
        self.tree.get_selection().connect("changed", self.show_detail)
        ranking_box.pack_start(self.detail, False, False, 0)
        detail_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.detail_notice = styled(label(), "route-detail-notice")
        self.detail_notice.set_no_show_all(True)
        detail_body.pack_start(self.detail_notice, False, False, 0)
        self.page = ClaudeDetailPage()
        detail_body.pack_start(self.page, True, True, 0)
        self.stack.add_named(detail_body, "details")
        self.sourcebar.show_all()
        self.management.sources_page.show_all()
        self.management.proxy_page.show_all()
        self.stats_view.page.show_all()
        self.connections_view.page.show_all()
        self.settings_page.page.show_all()
        self.home.page.show_all()
        overview.show_all()
        detail_body.show_all()
        self.stack.set_visible_child_name("overview")
        for name, callback in (("back-to-list", self.back_to_list), ("route-details", self.open_detail)):
            action = Gio.SimpleAction.new(name, None)
            action.set_enabled(name == "route-details")
            action.connect("activate", callback)
            self.add_action(action)
        application.set_accels_for_action("win.back-to-list", ["<Alt>Left","Escape"])
        self.available_update = None
        self.pending_update_prompt = None
        self.update_checking = False
        self._update_dialog_open = False
        self.refresh()
        timer = GLib.timeout_add_seconds(2, self.refresh_visible)
        update_timer = GLib.timeout_add_seconds(6, self._auto_check_update_once)
        update_poll_timer = GLib.timeout_add_seconds(1800, self._auto_check_update_poll)
        self.connect("map-event", lambda *_: self._schedule_pending_update_prompt())
        def cleanup_timers(*_):
            for src_id in (timer, update_timer, update_poll_timer):
                if src_id:
                    try:
                        GLib.source_remove(src_id)
                    except ValueError:
                        pass
        self.connect("destroy", cleanup_timers)

    def _auto_check_update_once(self):
        if linux_updater.should_auto_check():
            self.check_updates(manual=False)
        return False

    def _auto_check_update_poll(self):
        if linux_updater.should_auto_check():
            self.check_updates(manual=False)
        return True

    def _schedule_pending_update_prompt(self):
        if self.pending_update_prompt and not self._update_dialog_open:
            GLib.idle_add(self._maybe_prompt_pending_update)
        return False

    def _maybe_prompt_pending_update(self):
        info = self.pending_update_prompt
        if not info or self._update_dialog_open or not self.get_visible():
            return False
        self.pending_update_prompt = None
        if linux_updater.should_prompt_version(info.get("latest")):
            linux_updater.set_prompted_version(info["latest"])
            self.open_update_dialog(info, allow_skip=True)
        return False

    def _maybe_prompt_update(self, info):
        if not info or not linux_updater.should_prompt_version(info.get("latest")):
            return
        if self.get_visible() and not self._update_dialog_open:
            self.pending_update_prompt = None
            linux_updater.set_prompted_version(info["latest"])
            self.open_update_dialog(info, allow_skip=True)
        else:
            self.pending_update_prompt = info

    def _sync_update_badge(self):
        info = self.available_update
        if self.settings_update_dot is not None:
            self.settings_update_dot.set_visible(bool(info))
        if "settings" in self.nav_buttons:
            tip = f"设置（发现新版本 v{info['latest']}）" if info else "设置"
            self.nav_buttons["settings"].set_tooltip_text(tip)
        self.settings_page.set_update_state(available=info)
        setter = getattr(self, "tray_set_update", None)
        if callable(setter):
            setter(info)

    def open_available_update(self):
        info = self.available_update
        if info:
            age = time.time() - float(info.get("checked_at") or 0)
            if age >= linux_updater.CACHE_FRESH_SECONDS and not self.update_checking:
                self.check_updates(manual=True, fallback_info=info, allow_skip_on_manual=True)
                return
            self.pending_update_prompt = None
            linux_updater.set_prompted_version(info["latest"])
            self.open_update_dialog(info, allow_skip=True)
        else:
            self.check_updates(manual=True)

    def check_updates(self, manual=False, fallback_info=None, allow_skip_on_manual=False):
        if self.update_checking:
            return
        self.update_checking = True
        if manual:
            self.settings_page.set_update_state("正在检查…", busy=True, available=self.available_update)

        def worker():
            try:
                info = linux_updater.check_for_update(record=True)
                GLib.idle_add(finish, True, info)
            except Exception as err:
                GLib.idle_add(finish, False, err)

        def finish(ok, payload):
            self.update_checking = False
            if not ok:
                if fallback_info:
                    self.settings_page.set_update_state("", busy=False, available=fallback_info)
                    self.open_update_dialog(fallback_info, allow_skip=True)
                    return False
                if manual:
                    msg = str(payload) if isinstance(payload, linux_updater.UpdateError) else "检查更新失败，请稍后重试。"
                    self.settings_page.set_update_state(msg, busy=False, available=self.available_update)
                return False
            info = payload
            if not info.get("has_update"):
                self.available_update = None
                self.pending_update_prompt = None
                self._sync_update_badge()
                if manual:
                    self.settings_page.set_update_state("已是最新", busy=False, available=None)
                return False
            if not manual and linux_updater.skipped_version() == info["latest"]:
                self.pending_update_prompt = None
                return False
            self.available_update = info
            self._sync_update_badge()
            if manual:
                self.pending_update_prompt = None
                linux_updater.set_prompted_version(info["latest"])
                self.open_update_dialog(info, allow_skip=allow_skip_on_manual)
            else:
                self._maybe_prompt_update(info)
            return False

        threading.Thread(target=worker, daemon=True).start()

    def open_update_dialog(self, info, allow_skip=True):
        if not info or self._update_dialog_open:
            return
        self._update_dialog_open = True
        dialog = Gtk.Dialog(title=f"发现新版本 v{info['latest']}", transient_for=self, modal=True,
                            destroy_with_parent=True, use_header_bar=True)
        dialog.connect("destroy", lambda *_: setattr(self, "_update_dialog_open", False))
        styled(dialog, "route-shell")
        dialog.set_default_size(520, 380)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, border_width=18)
        dialog.get_content_area().pack_start(body, True, True, 0)

        headline = styled(label(f"Ferry v{info['current']}  →  v{info['latest']}"), "route-title")
        body.pack_start(headline, False, False, 0)
        if info.get("can_self_update") and info.get("deb_managed"):
            sub_txt = "点击「立即升级」将下载新版 .deb 并做 SHA-256 校验，通过系统密码授权后自动完成升级。"
        elif info.get("can_self_update"):
            sub_txt = "点击「立即升级」将通过 SHA-256 校验自动升级（无需 sudo，后台代理不中断）。"
        else:
            sub_txt = "请前往 Release 页面手动下载安装包升级。"
        body.pack_start(styled(label(sub_txt), "route-kicker"), False, False, 0)

        scroll = styled(Gtk.ScrolledWindow(), "update-notes-box")
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(160)
        notes_view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        notes_view.set_left_margin(12)
        notes_view.set_right_margin(12)
        notes_view.set_top_margin(10)
        notes_view.set_bottom_margin(10)
        buf = notes_view.get_buffer()
        h_tag = buf.create_tag("heading", weight=Pango.Weight.BOLD, scale=1.08, pixels_above_lines=4, pixels_below_lines=3)
        b_tag = buf.create_tag("bold", weight=Pango.Weight.BOLD)
        c_tag = buf.create_tag("code", family="monospace")
        raw_notes = (info.get("notes") or "详见 GitHub Release 发布说明。").strip()
        for idx, line in enumerate(raw_notes.splitlines()):
            if idx:
                buf.insert(buf.get_end_iter(), "\n")
            stripped = line.strip()
            if stripped.startswith("#"):
                text_line = stripped.lstrip("#").strip()
                buf.insert_with_tags(buf.get_end_iter(), text_line, h_tag)
                continue
            if stripped.startswith(("- ", "* ")):
                line = "  • " + stripped[2:]
            pos = 0
            for m in __import__("re").finditer(r"(\*\*[^*]+\*\*|`[^`]+`)", line):
                if m.start() > pos:
                    buf.insert(buf.get_end_iter(), line[pos:m.start()])
                token = m.group(0)
                if token.startswith("**"):
                    buf.insert_with_tags(buf.get_end_iter(), token[2:-2], b_tag)
                else:
                    buf.insert_with_tags(buf.get_end_iter(), token[1:-1], c_tag)
                pos = m.end()
            if pos < len(line):
                buf.insert(buf.get_end_iter(), line[pos:])
        scroll.add(notes_view)
        body.pack_start(scroll, True, True, 0)

        status_lbl = styled(label(""), "route-kicker")
        status_lbl.set_no_show_all(True)
        bar = styled(Gtk.ProgressBar(show_text=True), "route-progress")
        bar.set_no_show_all(True)
        body.pack_start(status_lbl, False, False, 0)
        body.pack_start(bar, False, False, 0)

        actions = Gtk.Box(spacing=8)
        body.pack_start(actions, False, False, 0)
        cancel_event = threading.Event()
        state = {"busy": False}

        def open_release(*_):
            Gtk.show_uri_on_window(dialog, info.get("url") or linux_updater.RELEASES_URL, Gdk.CURRENT_TIME)

        release_btn = styled(Gtk.Button(label="查看 Release"), "route-secondary")
        release_btn.connect("clicked", open_release)
        actions.pack_start(release_btn, False, False, 0)

        skip_btn = None
        if allow_skip:
            skip_btn = styled(Gtk.Button(label="跳过此版本"), "route-secondary")
            def do_skip(*_):
                linux_updater.set_skipped_version(info["latest"])
                self.available_update = None
                self._sync_update_badge()
                dialog.destroy()
            skip_btn.connect("clicked", do_skip)
            actions.pack_start(skip_btn, False, False, 0)

        close_btn = styled(Gtk.Button(label="稍后再说"), "route-secondary")
        def on_close(*_):
            if state["busy"]:
                cancel_event.set()
                status_lbl.set_text("正在取消…")
                return
            dialog.destroy()
        close_btn.connect("clicked", on_close)

        if info.get("can_self_update"):
            upgrade_btn = styled(Gtk.Button(label="立即升级"), "route-primary")
            def start_upgrade(*_):
                if state["busy"]:
                    return
                state["busy"] = True
                cancel_event.clear()
                upgrade_btn.set_sensitive(False)
                if skip_btn is not None:
                    skip_btn.set_sensitive(False)
                close_btn.set_label("取消")
                status_lbl.set_text("正在准备升级…")
                status_lbl.show()
                bar.show()

                def on_progress(stage, done, total):
                    def apply():
                        status_lbl.set_text(stage)
                        if total > 0:
                            frac = min(1.0, done / total)
                            bar.set_fraction(frac)
                            bar.set_text(f"{done / 1048576:.1f} / {total / 1048576:.1f} MB")
                        else:
                            bar.pulse()
                            bar.set_text(stage)
                        return False
                    GLib.idle_add(apply)

                def run():
                    try:
                        archive = linux_updater.download_and_verify(
                            info, on_progress=on_progress, cancel_event=cancel_event
                        )
                        linux_updater.apply_update(info, archive, on_progress=on_progress)
                        GLib.idle_add(done_cb, True, None)
                    except Exception as err:
                        GLib.idle_add(done_cb, False, err)

                def done_cb(ok, err):
                    state["busy"] = False
                    close_btn.set_label("关闭")
                    if not ok:
                        upgrade_btn.set_sensitive(True)
                        if skip_btn is not None:
                            skip_btn.set_sensitive(True)
                        bar.hide()
                        if isinstance(err, linux_updater.UpdateCancelled):
                            status_lbl.set_text("已取消下载。")
                        else:
                            status_lbl.set_text(str(err) or "升级未完成，请前往 Release 页面手动更新。")
                        return False
                    status_lbl.set_text("升级完成，正在重新打开 Ferry…")
                    dialog.destroy()
                    try:
                        linux_updater.relaunch_gui()
                    except OSError:
                        pass
                    self.get_application().quit()
                    return False

                threading.Thread(target=run, daemon=True).start()
            upgrade_btn.connect("clicked", start_upgrade)
            actions.pack_end(upgrade_btn, False, False, 0)
        actions.pack_end(close_btn, False, False, 0)

        dialog.connect("delete-event", lambda *_: True if state["busy"] else False)
        dialog.show_all()

    def refresh_visible(self):
        self.refresh_power(poll=True)
        if self.get_mapped():
            self.refresh()
        return GLib.SOURCE_CONTINUE

    def reflow(self, _widget, allocation):
        wide = allocation.width >= 910
        if getattr(self, "_pending_wide", None) == wide:
            return
        self._pending_wide = wide
        def apply():
            if self._pending_wide == wide:
                self.settings_page.set_wide(wide)
                self.home.set_wide(wide)
                self.sourcebar.set_size_request(175 if wide else 84, -1)
                for item in self.nav_buttons.values():
                    row = item.get_child()
                    row.set_orientation(Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL)
                    row.set_spacing(11 if wide else 3)
                    title = row.get_children()[1]
                    title.set_xalign(0 if wide else .5)
                    if wide:
                        title.get_style_context().remove_class("compact-nav")
                    else:
                        title.get_style_context().add_class("compact-nav")
                for item in self.nav_labels + self.target.labels:
                    item.set_visible(wide)
                self.queue_resize()
            return False
        GLib.idle_add(apply)

    def open_service(self, key):
        self.target.set_active_id(key)
        self.navigate("overview")

    def ai_clicked(self, button):
        if (not self.syncing_target and button.get_active()
                and self.stack.get_visible_child_name() != "overview"):
            self.navigate("overview")

    def navigate(self, page):
        if self.stack.get_visible_child_name() == "details":
            self.back_to_list()
        self.stack.set_visible_child_name(page)
        self.check.set_visible(page == "overview")
        for key, item in self.nav_buttons.items():
            ctx = item.get_style_context()
            if key == page:
                ctx.add_class("active-section")
            else:
                ctx.remove_class("active-section")
        ctx = self.target.get_style_context()
        if page == "overview":
            ctx.remove_class("inactive-targets")
        else:
            ctx.add_class("inactive-targets")
        self.refresh()

    def selected_claude_node(self):
        if self.target.get_active_id() != "claude" or not self.claude_report.get("table"):
            return None
        model, selected = self.tree.get_selection().get_selected()
        name = model[selected][0] if selected is not None else None
        if name in self.claude_report.get("skipped", {}):
            return None
        return name

    def activate_row(self, tree, path, _column):
        if self.target.get_active_id() == "claude":
            tree.get_selection().select_path(path)
            self.open_detail()

    def show_navigation(self, details):
        self.lookup_action("back-to-list").set_enabled(details)
        self.back_button.set_visible(details)
        self.retest_button.set_visible(details)
        for widget in (self.brand,self.check):
            widget.set_visible(not details)

    def open_detail(self, *_):
        node = self.selected_claude_node()
        if node:
            self.show_environment(node)

    def open_environment(self, *_):
        self.show_environment(None)

    def show_environment(self, node):
        if self.target.get_active_id() != "claude" or self.stack.get_visible_child_name() != "overview":
            return
        model, selected = self.tree.get_selection().get_selected()
        self.list_position = (model[selected][0] if selected is not None else None,
                              self.scroll.get_hadjustment().get_value(), self.scroll.get_vadjustment().get_value())
        self.detail_node = node
        self.retest_error = ""
        self.page.buttons["route"].set_active(True)
        self.show_navigation(True)
        self.stack.set_visible_child_name("details")
        self.update_detail_page()
        self.back_button.grab_focus()

    def back_to_list(self, *_):
        if self.stack.get_visible_child_name() != "details":
            return
        self.detail_node = None
        self.retest_error = ""
        self.show_navigation(False)
        self.stack.set_visible_child_name("overview")
        self.tree.grab_focus()
        saved = self.list_position
        self.list_position = None
        if saved:
            def restore():
                if (self.stack.get_visible_child_name() == "overview"
                        and not self.detail_node and self.target.get_active_id() == "claude"):
                    selected = next((r for r in self.list if r[0] == saved[0]), None)
                    if selected is not None:
                        self.tree.set_cursor(selected.path, None, False)
                    self.scroll.get_hadjustment().set_value(saved[1])
                    self.scroll.get_vadjustment().set_value(saved[2])
                return GLib.SOURCE_REMOVE
            GLib.idle_add(restore)

    def retest_detail(self, *_):
        if self.stack.get_visible_child_name() != "details" or not self.retest_button.get_sensitive():
            return
        node = self.detail_node
        self.retest_submitting = True
        self.retest_error = ""
        self.update_detail_page()

        def finish(error):
            self.retest_submitting = False
            if self.detail_node == node and self.stack.get_visible_child_name() == "details":
                self.retest_error = error
            self.refresh()
            return GLib.SOURCE_REMOVE

        def submit():
            try:
                route_tool.request_claude_checks(node)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                GLib.idle_add(finish, "未能提交环境检测，请重试。")
            else:
                GLib.idle_add(finish, "")
        threading.Thread(target=submit, daemon=True).start()

    def update_detail_page(self):
        report = self.claude_report
        checks = report.get("claude_checks") or {}
        main = report.get("current")
        last_choice = max(report.get("checked") or 0, (report.get("last_change") or {}).get("ts") or 0)
        if checks.get("desktop_choice") and (not main or (checks.get("updated") or 0) > last_choice):
            main = checks["desktop_choice"]
        known = self.detail_node is None or any(row["name"] == self.detail_node for row in report.get("table", []))
        message = ""
        try:
            state = route_tool.claude_check_status()
        except (OSError, ValueError):
            state = "unknown"
            message = "暂时无法读取检测任务状态。"
        if not known:
            message = "这条线路已不在最近一次检测清单中。"
        if self.retest_submitting:
            state = "submitting"
        self.retest_button.set_label({"submitting": "正在提交…", "queued": "检测已排队",
                                     "running": "检测中…"}.get(state, "重新检测"))
        configured = subscription.enabled() or route_tool.control.verge_configured()
        stopped = subscription.stopped()
        tip = "复测线路出口，并更新桌面默认网络和本机浏览器的结果"
        if not configured:
            tip = "请先添加订阅，再进行环境检测。"
        elif stopped:
            tip = "请先启动代理，再进行环境检测。"
        self.page.update_results(self.detail_node or main, report, tip if not configured or stopped else "暂无检测记录")
        self.retest_button.set_tooltip_text(tip)
        self.retest_button.set_sensitive(known and configured and state == "idle" and not stopped
                                         and self.pending_target is None)
        self.detail_notice.set_text(self.retest_error or message)
        self.detail_notice.set_visible(bool(self.retest_error or message))

    def change_target(self, selector):
        preset = selector.get_active_id()
        if preset not in PRESETS:
            return
        self.pending_target = preset
        self.refresh()

    def viewed_target(self):
        if self.pending_target is None:
            return route_tool.get_preset()
        try:
            route_tool.select_preset(self.pending_target, wait=False)
            self.action_error = ""
        except BlockingIOError:
            # Browse the cached report now. The GTK refresh timer retries the
            # last requested target after the background worker releases it.
            return self.pending_target
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.action_error = "检测目标切换未确认，请查看后台状态后重试。"
        self.pending_target = None
        return route_tool.get_preset()

    def display_target(self, preset):
        if self.target.get_active_id() != preset:
            self.syncing_target = True
            self.target.handler_block(self.target_handler)
            try:
                self.target.set_active_id(preset)
            finally:
                self.target.handler_unblock(self.target_handler)
                self.syncing_target = False
        self.page_title.set_text(PRESETS[preset].title)
        spec = PRESETS[preset]
        for index, endpoint in enumerate(spec.labels, start=3):
            self.tree.get_column(index).set_title(f"{endpoint} P90")

    def refresh(self):
        self.refresh_power()
        if self.stack.get_visible_child_name() == "stats":
            self.stats_view.refresh()
            return True
        if self.stack.get_visible_child_name() == "connections":
            self.connections_view.refresh()
            return True
        try:
            preset = self.viewed_target()
            report = route_tool.read_report(preset)
            if report.get("preset", DEFAULT_PRESET) != preset:
                report = {}
            error = route_tool.read_json("error.json")
            if error.get("preset", DEFAULT_PRESET) != preset:
                error = {}
            job = route_tool.progress()
            paused = route_tool.paused()
            scheduled = route_tool.scheduled_enabled()
            prefs = route_tool.preferences()
            pending = route_tool.request_pending(preset)
            self.refresh_management()
        except (OSError, ValueError):
            notice = self.detail_notice if self.stack.get_visible_child_name() == "details" else self.notice
            notice.set_text("暂时无法读取检测状态，将自动重试。")
            notice.show()
            return True
        set_mode(prefs["theme"])
        self.display_target(preset)
        self.claude_report = report if preset == "claude" else {}
        self.environment_button.set_visible(preset == "claude")
        self.pick.set_visible(bool(report.get("table")))
        if self.stack.get_visible_child_name() == "details":
            if preset == "claude":
                self.update_detail_page()
            else:
                self.back_to_list()
        job_preset = job.get("preset", DEFAULT_PRESET)
        other_job = bool(job) and job_preset != preset
        running = bool(job) and not other_job
        full_scan = running and job.get("full_scan", job.get("phase") == "全量检测")
        submitting = preset in self.submitting_scans
        if submitting:
            button_text = "正在提交…"
        elif pending:
            button_text = "全检已排队"
        elif full_scan:
            button_text = "全检进行中"
        else:
            button_text = "开始全检" if job else "开始检测"
        if self.check.get_label() != button_text:
            self.check.set_label(button_text)
            icon_name = "content-loading-symbolic" if submitting or pending or full_scan else "media-playback-start-symbolic"
            self.check.get_image().set_from_icon_name(icon_name, Gtk.IconSize.BUTTON)
        self.check.set_sensitive(not subscription.stopped() and self.pending_target is None and not (pending or submitting or full_scan))
        for button, handler, active in ((self.scheduled, self.schedule_handler, scheduled),
                                        (self.auto_select, self.auto_handler, not paused)):
            if button.get_active() != active:
                with button.handler_block(handler):
                    button.set_active(active)
        self.rail_mode.set_text("独立订阅" if subscription.enabled() else "Clash 兼容模式" if route_tool.control.verge_configured() else "尚未添加订阅")
        if self.stack.get_visible_child_name() == "home":
            imported = subscription.enabled()
            other_reports = {key:report if key == preset else route_tool.read_json(route_tool.scoped_file("report",key))
                             for key in PRESETS}
            source = f"{self.management.count} 份订阅" if imported else self.rail_mode.get_text()
            self.home.sync(other_reports, source, scheduled, not paused, job)
            if subscription.stopped():
                self.home.automation.set_text("已停止")
            home_issues = []
            if imported and self.power_state == "running":
                try:
                    import desktop_client
                    import system_proxy
                    if system_proxy.status() == "on":
                        home_issues = desktop_client.audit_running_clients(subscription.proxy_port())
                except Exception:
                    home_issues = []
            self.home.set_client_issues(home_issues)
        if self.stack.get_visible_child_name() == "settings":
            self.settings_page.sync(prefs, scheduled, not paused, self.rail_mode.get_text(),
                                    preset, self.settings_error)
        current_row = next((r for r in report.get("table", []) if r["name"] == report.get("current")), None)
        self.mode.set_text(route_tool.row_status(current_row) if current_row else "检测中" if running else "等待检测")
        self.mode.set_tooltip_text("上次检测时主线的评估结果")
        ctx = self.mode.get_style_context()
        for css in ("state-good", "state-warning"):
            ctx.remove_class(css)
        if current_row:
            ctx.add_class("state-good" if current_row.get("ready") and current_row.get("transport_level") != "high"
                          and "偏高" not in self.mode.get_text() else "state-warning")
        scanning_node = job.get("current") if not other_job else None
        node = scanning_node or report.get("current")
        self.node_caption.set_text("本轮开始时的线路" if scanning_node else "当前主线 · 上次确认")
        self.current.set_text(node or "尚无检测记录")
        hold = report.get("manual_until", 0)
        self.current.set_tooltip_text(f"{node}\n手动选线保护至 {clock(hold)}" if node and hold > time.time() else node)
        count, total = report.get("full_ok"), report.get("last_full_count")
        self.pass_count.set_text(f"全检通过 {count} / {total}" if count is not None and total else "等待全检")
        self.pass_count.set_tooltip_text(f"最近全检　{clock(report.get('last_full'))}")
        checked = report.get("checked")
        last = time.localtime(checked) if checked else None
        same_day = bool(last and last[:3] == time.localtime()[:3])
        self.last_check.set_text("最近检测　" + (time.strftime("%H:%M" if same_day else "%m-%d %H:%M", last) if last else "—"))
        self.last_check.set_tooltip_text(clock(checked))
        backup = report.get("standby") if time.time() - (checked or 0) <= route_tool.ranking.PAIR_GAP_SECONDS else None
        self.backup.set_text(backup or "待确认")
        self.backup.set_tooltip_text(backup or "本轮尚无近期复核达标的备用线路记录。")
        message = self.action_error
        if not message and error:
            message = f"上次检测未完成（{clock(error.get('ts'))}）　{error.get('message', '')}"
        if not message:
            message = "\n".join(filter(None, (report.get("switch_error"), report.get("refresh_warning"))))
        self.notice.set_text(message)
        self.notice.set_visible(bool(message))
        self.bar.set_visible(bool(job))
        if job:
            total = job.get("total", 0)
            count = job.get("done", 0)
            spec = PRESETS.get(job_preset)
            name = spec.title if spec else "其他目标"
            text = f"{name}　{job.get('phase', '检测中')}"
            if total > 0:
                fraction = max(0, min(1, count / total))
                self.bar.set_fraction(fraction)
                percent = f"{fraction * 100:.1f}".removesuffix(".0") + "%"
                if 0 < fraction and percent == "0%":
                    percent = "<0.1%"
                elif fraction < 1 and percent == "100%":
                    percent = ">99.9%"
                text += "　" + percent
                self.bar.set_tooltip_text(f"本阶段已完成 {count} / {total}")
            else:
                self.bar.pulse()
                self.bar.set_tooltip_text(None)
            self.bar.set_text(text)
        preview = running and not report.get("table") and job.get("line_count") is not None
        self.ranking_title.set_text("最近测完的线路" if preview else "线路排名")
        if preview:
            self.pass_count.set_text("")
        elif running and report.get("table"):
            self.pass_count.set_text("显示上次检测结果")
        progress_key = (job.get("started"), job.get("done")) if preview else None
        key = (preset, report.get("checked"), report.get("current"), self.pending_target is not None, progress_key)
        if key != self.report_key:
            same_target = self.report_key is not None and self.report_key[0] == preset
            if preview:
                self.rebuild({"table":job.get("recent", [])}, same_target)
                self.count.set_text(f"共 {job['line_count']} 条线路")
            else:
                self.rebuild(report, same_target)
            self.report_key = key
        return True

    def rebuild(self, report, preserve_view):
        selection = self.tree.get_selection()
        model, active = selection.get_selected()
        selected = model[active][0] if preserve_view and active is not None else None
        old_scroll = self.scroll.get_vadjustment().get_value() if preserve_view else 0
        table = report.get("table", [])
        self.pick_rows = {r["name"]:r["signature"] for r in table if r.get("signature") and r["name"] != report.get("current")}
        self.pick_context = report.get("context")
        if table and not any(r.get("signature") for r in table) and self.pick_context:
            # Older compatibility-mode reports kept signatures in state only.
            state = route_tool.read_json(route_tool.scoped_file("state", self.target.get_active_id()))
            if state.get("context") == self.pick_context:
                self.pick_rows = {r["name"]:state["signatures"][r["name"]] for r in table
                                  if r["name"] != report.get("current") and r["name"] in state.get("signatures", {})}
        skipped = report.get("skipped", {})
        self.list.clear()
        self.details.clear()
        self.count.set_text(f"{len(table)} 条线路" + (f" · {len(skipped)} 项跳过" if skipped else ""))
        for row in table:
            samples = row["samples"]
            status = route_tool.row_status(row)
            if row["name"] == report.get("current"):
                status = "当前 · " + status
            elif row["name"] == report.get("standby"):
                status = "备线 · " + status
            if "country" in row:
                status += " · " + (row["country"] or "地区未知")
            mult = row.get("multiplier")
            if mult is None:
                mult = route_tool.ranking.node_multiplier(row["name"])
            if mult != 1.0:
                status += " · " + route_tool.ranking.format_multiplier(mult)
            rate = row.get("rate")
            pair = slot_values(row)
            g, a = pair if pair is not None else (None, None)
            desc = error_text(row["error"]) if row.get("error") else status
            if row.get("error") and mult != 1.0:
                desc += " · 倍率 " + route_tool.ranking.format_multiplier(mult)
            if row.get("source"):
                desc = f"订阅「{row['source']}」 · " + desc
            if row.get("retrans") is not None:
                desc += f" · TCP 重传字节占比 {row['retrans']:.1%}（{row.get('transport_samples',0)} 轮）"
                if row.get("transport_level") == "high" and row.get("error"):
                    desc += " · 连续高重传"
            self.details[row["name"]] = desc
            self.list.append([row["name"], status, "—" if rate is None else f"{rate:.0%}",
                              duration(g), duration(a), str(samples), -1 if rate is None else rate,
                              float("inf") if g is None else g, float("inf") if a is None else a,
                              samples, GLib.markup_escape_text(row["name"]+"　"+desc)])
        for name, detail in skipped.items():
            self.details[name] = str(detail)
            self.list.append([name, "未参与", "—", "—", "—", "—", -1, float("inf"), float("inf"),
                              0, GLib.markup_escape_text(name+"　"+str(detail))])
        selected = selected or report.get("current")
        if selected:
            for row in self.list:
                if row[0] == selected:
                    selection.select_iter(row.iter)
                    break
        if old_scroll:
            def restore():
                self.scroll.get_vadjustment().set_value(old_scroll)
                return False
            GLib.idle_add(restore)
        self.show_detail(selection)

    def show_detail(self, selection):
        model, active = selection.get_selected()
        name = model[active][0] if active is not None else None
        self.pick.set_sensitive(not self.pick_busy and self.pending_target is None and name in self.pick_rows)
        self.detail.set_text(f"{name}　{self.details.get(name, '')}" if name else "")
        self.detail.set_visible(bool(name))


def show():
    GLib.set_application_name(APP_NAME)
    GLib.set_prgname("local.ferry.App")
    Gdk.set_program_class("local.ferry.App")
    app = Gtk.Application(application_id="local.ferry.App")
    def activate(application):
        windows = application.get_windows()
        if windows:
            window = application.get_active_window() or windows[0]
        else:
            window = RouteWindow(application)
            quit_action = Gio.SimpleAction.new("quit", None)
            quit_action.connect("activate", window.quit_ferry)
            application.add_action(quit_action)
            application.set_accels_for_action("app.quit", ["<Primary>q"])
            tray.attach(window)
            window.show_all()
            window.navigate("home")
            window.show_detail(window.tree.get_selection())
        window.present()
    app.connect("activate", activate)
    return app.run([])
