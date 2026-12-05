"""GTK desktop view of the local measurements and switch decisions."""

import subprocess
import socket
import threading
from pathlib import Path
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango

from appearance import load_style, set_mode
from detail_view import ClaudeDetailPage
from management_view import ManagementView
from connections_view import ConnectionsView
from subscription_stats_view import SubscriptionStatsView
from home_view import HomeView
from settings_view import SettingsView
import route_tool
import subscription
from targets import DEFAULT_PRESET, PRESETS


def styled(widget, css_class):
    widget.get_style_context().add_class(css_class)
    return widget


def icon(name, size=Gtk.IconSize.BUTTON):
    return Gtk.Image.new_from_icon_name(name, size)


def brand_pixbuf(preset, size):
    path = Path(__file__).with_name("brand") / (preset.title + ".png")
    return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True)


class TargetSelector(Gtk.Box):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self.buttons = {}
        first = None
        for key, spec in PRESETS.items():
            button = styled(Gtk.RadioButton.new_from_widget(first), "route-nav-row")
            row = Gtk.Box(spacing=11)
            symbol = Gtk.Image.new_from_pixbuf(brand_pixbuf(spec, 27))
            symbol.set_valign(Gtk.Align.CENTER)
            row.pack_start(symbol, False, False, 0)
            row.pack_start(styled(label(spec.title), "route-nav-name"), True, True, 0)
            button.add(row)
            button.get_accessible().set_name(spec.title)
            first = first or button
            button.set_mode(False)
            button.set_tooltip_text(spec.description)
            button.connect("toggled", self.toggled)
            self.pack_start(button, False, False, 0)
            self.buttons[key] = button
        self.labels = [button.get_child().get_children()[1] for button in self.buttons.values()]

    def toggled(self, button):
        if button.get_active():
            self.emit("changed")

    def get_active_id(self):
        return next((key for key, button in self.buttons.items() if button.get_active()), None)

    def set_active_id(self, key):
        if key in self.buttons:
            self.buttons[key].set_active(True)


def label(text="", muted=False):
    widget = Gtk.Label(label=text, xalign=0)
    widget.set_line_wrap(True)
    if muted:
        styled(widget, "route-muted")
    return widget


def clock(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "尚无记录"


def duration(value):
    return "—" if value is None else f"{value:.2f} 秒"


def error_text(code):
    names = {"timeout":"超时", "connect":"连接失败", "tls":"TLS 握手失败",
             "challenge":"出现验证页面", "region-block":"地区受限", "unexpected-page":"返回了其他页面",
             "unexpected-auth-response":"认证入口返回内容异常", "empty-reply":"未收到响应"}
    return " / ".join(names.get(part, part) for part in code.split(" / "))


class RouteWindow(Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title="AI 线路优选")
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

        header = styled(Gtk.HeaderBar(title="AI 线路优选", show_close_button=True), "route-header")
        self.set_titlebar(header)
        # Keep a single left-aligned title alongside the controls in the titlebar.
        header.set_custom_title(Gtk.Box())
        icon_path = str(Path(__file__).with_name("ai-route.png"))
        self.set_icon_from_file(icon_path)
        logo = Gtk.Image.new_from_pixbuf(GdkPixbuf.Pixbuf.new_from_file_at_scale(icon_path, 33, 33, True))
        self.brand = Gtk.Box(spacing=7)
        self.brand.pack_start(logo, False, False, 0)
        self.brand.pack_start(styled(label("AI 线路优选"), "route-brand"), False, False, 0)
        header.pack_start(self.brand)
        self.back_button = styled(Gtk.Button(label="返回线路列表"),"route-secondary")
        self.back_button.set_image(icon("go-previous-symbolic"))
        self.back_button.set_always_show_image(True)
        self.back_button.set_valign(Gtk.Align.CENTER)
        self.back_button.set_tooltip_text("返回线路列表（Alt+←）")
        self.back_button.connect("clicked", self.back_to_list)
        self.detail_title = styled(label(), "route-brand")
        self.detail_title.set_line_wrap(False)
        self.detail_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.detail_title.set_max_width_chars(26)
        self.detail_nav = Gtk.Box(spacing=13)
        self.detail_nav.pack_start(self.back_button, False, False, 0)
        self.detail_nav.pack_start(self.detail_title, True, True, 0)
        header.pack_start(self.detail_nav)
        self.detail_nav.show_all()
        self.detail_nav.set_no_show_all(True)
        self.detail_nav.hide()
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
        self.retest_button.set_tooltip_text("仅重新检测这条线路的 Claude 网络与浏览器环境")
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
        def nav_button(key, title, glyph):
            item = styled(Gtk.Button(),"route-nav-row")
            contents = Gtk.Box(spacing=11)
            contents.pack_start(icon(glyph,Gtk.IconSize.LARGE_TOOLBAR),False,False,0)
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
                                         self.launch_proxy_app, self.open_subscription, self.core_action, self.desktop_action)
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
        self.decision = styled(label(),"route-muted")
        body.pack_start(self.decision,False,False,0)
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
        self.detail_button = styled(Gtk.Button(label="查看详情"),"route-secondary")
        self.detail_button.set_image(icon("go-next-symbolic", Gtk.IconSize.MENU))
        self.detail_button.set_image_position(Gtk.PositionType.RIGHT)
        self.detail_button.set_always_show_image(True)
        self.detail_button.set_tooltip_text("打开所选线路的 Claude 环境详情，也可双击线路")
        self.detail_button.connect("clicked", self.open_detail)
        self.detail_button.show_all()
        self.detail_button.set_no_show_all(True)
        self.pick = styled(Gtk.Button(label="使用所选线路"), "route-secondary")
        self.pick.set_no_show_all(True)
        self.pick.set_tooltip_text("手动选用订阅节点，新连接将走该线路。自动优选会在设置的保护期内保留此选择。")
        self.pick.connect("clicked", self.pick_route)
        self.pick_busy = False
        self.pick_rows = {}
        self.pick_context = None
        ranking_header.pack_end(self.pick, False, False, 4)
        ranking_header.pack_end(self.detail_button, False, False, 0)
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
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_min_content_height(100)
        self.scroll.add(self.tree)
        ranking_box.pack_start(self.scroll, True, True, 0)
        self.detail = styled(label(muted=True), "route-note")
        self.detail.set_no_show_all(True)
        self.tree.get_selection().connect("changed", self.show_detail)
        ranking_box.pack_start(self.detail, False, False, 0)
        self.foot = styled(label(), "route-kicker")
        body.pack_start(self.foot, False, False, 0)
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
        self.refresh()
        timer = GLib.timeout_add_seconds(2, self.refresh)
        self.connect("destroy", lambda *_: GLib.source_remove(timer))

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
        if self.detail_node:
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
        self.detail_nav.set_visible(details)
        self.retest_button.set_visible(details)
        for widget in (self.brand,self.check):
            widget.set_visible(not details)

    def open_detail(self, *_):
        node = self.selected_claude_node()
        if not node or self.detail_node is not None:
            return
        self.list_position = (self.scroll.get_hadjustment().get_value(),
                              self.scroll.get_vadjustment().get_value())
        self.detail_node = node
        self.retest_error = ""
        self.detail_title.set_text(node)
        self.detail_title.set_tooltip_text(node)
        self.update_detail_page()
        self.show_navigation(True)
        self.stack.set_visible_child_name("details")
        self.back_button.grab_focus()

    def back_to_list(self, *_):
        if self.detail_node is None:
            return
        previous_node = self.detail_node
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
                    selected = next((r for r in self.list if r[0] == previous_node), None)
                    if selected is not None:
                        self.tree.set_cursor(selected.path, None, False)
                    self.scroll.get_hadjustment().set_value(saved[0])
                    self.scroll.get_vadjustment().set_value(saved[1])
                return GLib.SOURCE_REMOVE
            GLib.idle_add(restore)

    def retest_detail(self, *_):
        node = self.detail_node
        if not node or not self.retest_button.get_sensitive():
            return
        try:
            route_tool.request_claude_checks(node)
            self.retest_error = ""
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            self.retest_error = "未能提交这条线路的检测请求，请稍后重试。"
        self.update_detail_page()

    def update_detail_page(self):
        if not self.detail_node:
            return
        self.page.update_results(self.detail_node,self.claude_report)
        known = any(row["name"] == self.detail_node for row in self.claude_report.get("table",[]))
        try:
            busy = route_tool.claude_checks_pending()
            message = "环境检测已排队或正在运行，完成后会更新本页。" if busy else ""
        except (OSError, ValueError):
            busy = True
            message = "暂时无法读取检测任务状态。"
        if not known:
            message = "这条线路已不在最近一次检测清单中。"
        self.retest_button.set_sensitive(known and not busy and self.pending_target is None)
        self.detail_notice.set_text(self.retest_error or message)
        self.detail_notice.set_visible(bool(self.retest_error or message))

    def open_subscription(self, *_):
        self.navigate("sources")

    def refresh_management(self):
        page = self.stack.get_visible_child_name()
        if page not in ("sources", "proxy", "home"):
            return
        path = subscription.directory() / "source.json"
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        if self.source_stamp != stamp:
            doc = subscription.load()
            records = []
            for src in doc.get("sources", []):
                kind = "本地文件" if "path" in src else "订阅链接"
                detail = f"{kind} · {len(src['nodes'])} 条线路 · 节点更新于 {clock(src['updated'])}"
                warning = subscription.refresh_warning(src)
                if warning:
                    detail += "\n" + warning
                records.append((src["label"], detail, src.get("usage", {})))
            self.management.set_sources(records)
            self.management.set_core_nodes(doc.get("nodes", []))
            self.source_stamp = stamp
            self.source_id = doc.get("id")
        if page == "proxy":
            engine = subscription.engine_state()["name"]
            ready = bool(stamp and subscription.sock_path().is_socket())
            if stamp and engine == "sing-box":
                try:
                    with socket.create_connection(("127.0.0.1", subscription.proxy_port()), timeout=0.1):
                        ready = True
                except OSError:
                    ready = False
            view = self.management
            import system_proxy
            try:
                desktop_state = system_proxy.status()
            except (RuntimeError, ValueError, OSError):
                desktop_state = "unavailable"
            view.desktop_command = "off" if desktop_state in ("on","external") else "on"
            view.desktop_action.set_label("恢复原系统代理" if view.desktop_command == "off" else "设为系统代理")
            idle = not (view.busy or view.core_busy or view.desktop_busy)
            view.desktop_action.set_sensitive(idle and desktop_state != "unavailable" and (ready or view.desktop_command == "off"))
            view.desktop_status.set_text({"on":"GNOME 系统代理已接管", "off":"GNOME 系统代理尚未接管",
                                         "external":"系统代理已被其他程序修改", "unavailable":"系统代理设置暂不可用"}[desktop_state]
                                         + " · 规则分流（大陆和局域网直连）")
            view.follow.set_sensitive(bool(idle and ready))
            with view.follow.handler_block(view.follow_handler):
                view.follow.set_active_id(subscription.general_follow())
            view.engine_label.set_text("代理内核 · " + engine)
            automatic = bool(stamp and route_tool.auto_core_enabled())
            status = "后台自动接管已启用" if automatic else "后台自动接管未启用"
            recovery = route_tool.read_json("core-recovery.json")
            if stamp and recovery.get("reason") and recovery.get("subscription") == self.source_id:
                status += f" · {clock(recovery['last'])} {recovery['reason']}"
            view.core_status.set_text(status)
            free = bool(stamp and not view.core_busy and not view.busy)
            other = "sing-box" if engine == "mihomo" else "Mihomo"
            view.core_use.set_label("切换到 " + other)
            record = route_tool.read_json("core-compare.json")
            node = view.core_node.get_active_id()
            view.core_use.set_sensitive(bool(free and record.get("passed") and record.get("active") == engine
                                        and record.get("preset") == view.core_preset.get_active_id()
                                        and (not node or record.get("node") == node)
                                        and 0 <= time.time()-record.get("checked",0) <= 600))
            view.core_compare.set_sensitive(free)
            view.core_restore.set_sensitive(free and engine == "sing-box")
            view.core_preset.set_sensitive(free)
            view.core_node.set_sensitive(free)
            self.management.set_proxy(bool(stamp), ready, f"127.0.0.1:{subscription.proxy_port()}")

    def remove_subscription(self, name):
        prompt = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   text=f"移除订阅「{name}」？")
        if self.management.count == 1:
            prompt.format_secondary_text("移除最后一份订阅会停止独立代理。")
        prompt.add_button("取消", Gtk.ResponseType.CANCEL)
        prompt.add_button("移除", Gtk.ResponseType.OK)
        confirmed = prompt.run() == Gtk.ResponseType.OK
        prompt.destroy()
        if confirmed:
            self.change_source("remove", None, name)

    def change_source(self, action, url=None, name=None):
        view = self.management
        if view.busy:
            return
        refreshing = action == "refresh"
        if refreshing:
            if name in view.refreshing or None in view.refreshing or (name is None and view.refreshing):
                return
            view.refreshing.add(name)
            view.feedback.set_text("正在后台更新订阅。若线路有变化，会在当前检测结束后应用。")
        else:
            view.busy = True
            view.feedback.set_text("正在处理订阅。")
        view.sync_actions()
        submitted_link, submitted_name = view.link.get_text(), view.name.get_text()

        def finish(message, success):
            if success and action in ("import","import-clash","import-file","import-qr"):
                if view.link.get_text() == submitted_link and view.name.get_text() == submitted_name:
                    if action == "import" and view.link.get_text().strip() == url:
                        view.link.set_text("")
                    view.name.set_text("")
            if refreshing:
                view.refreshing.discard(name)
            else:
                view.busy = False
            view.sync_actions()
            view.feedback.set_text(message)
            self.refresh()
            return False

        def run():
            try:
                message = route_tool.change_source(action, url, name)
            except Exception as err:
                message = str(err) if isinstance(err, route_tool.control.ControlError) else "订阅操作未完成。"
                GLib.idle_add(finish, message, False)
            else:
                GLib.idle_add(finish, message, True)
        threading.Thread(target=run, daemon=True).start()

    def core_action(self, action):
        view = self.management
        if view.core_busy or view.busy:
            return
        preset = view.core_preset.get_active_id()
        node = view.core_node.get_active_id() or None
        view.core_busy = True
        view.core_result.set_text("正在对照检测同一条线路…" if action == "compare" else "正在切换本地代理内核…")
        self.refresh_management()

        def finish(message):
            view.core_busy = False
            view.core_result.set_text(message)
            self.refresh()
            return False

        def run():
            try:
                message = route_tool.core_operation(action, preset, node)
            except Exception as err:
                message = str(err) if isinstance(err, RuntimeError) else "内核操作未完成。"
            GLib.idle_add(finish, message)
        threading.Thread(target=run, daemon=True).start()

    def desktop_action(self, action, preset=None):
        view = self.management
        if view.desktop_busy or not action:
            return
        view.desktop_busy = True
        view.desktop_feedback.set_text("正在更新代理设置…")
        self.refresh_management()

        def finish(message):
            view.desktop_busy = False
            view.desktop_feedback.set_text(message)
            self.refresh_management()
            return False

        def run():
            try:
                message = route_tool.desktop_operation(action,preset)
            except Exception as err:
                message = str(err) if isinstance(err,RuntimeError) else "无法更新系统代理或分流设置。"
            GLib.idle_add(finish,message)
        threading.Thread(target=run,daemon=True).start()


    def launch_proxy_app(self, *_):
        try:
            subscription.launch_antigravity()
            message = "已发送 Antigravity 启动请求。"
        except (OSError, RuntimeError) as err:
            message = str(err) if isinstance(err, route_tool.control.ControlError) else "启动失败。"
        self.management.proxy_feedback.set_text(message)

    def open_guide(self):
        guide = Path(__file__).resolve().with_name("使用说明.md")
        try:
            Gio.AppInfo.launch_default_for_uri(guide.as_uri(), None)
            self.settings_error = ""
        except GLib.Error:
            self.settings_error = f"无法打开说明。文件位置为 {guide}"
        self.refresh()

    def apply_setting(self, key, value):
        try:
            if key == "scheduled":
                route_tool.set_scheduled(value)
            elif key == "auto_select":
                route_tool.set_paused(not value)
            else:
                route_tool.set_preference(key, value)
            self.settings_error = self.action_error = ""
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.settings_error = self.action_error = "设置未能保存，请重试。"
        self.refresh()

    def toggle_schedule(self, toggle, *_):
        self.apply_setting("scheduled", toggle.get_active())

    def toggle_selection(self, toggle, *_):
        self.apply_setting("auto_select", toggle.get_active())

    def start_check(self, *_):
        if self.detail_node or not self.check.get_sensitive():
            return
        if not subscription.enabled() and not route_tool.control.verge_configured():
            self.open_subscription()
            return
        preset = self.target.get_active_id()
        self.submitting_scans.add(preset)
        self.action_error = ""
        self.refresh()

        def finish(error):
            self.submitting_scans.discard(preset)
            if self.target.get_active_id() == preset:
                self.action_error = error
            self.refresh()
            return False

        def submit():
            try:
                route_tool.request_full(preset)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                GLib.idle_add(finish, "未能提交全检，请重试。")
            else:
                GLib.idle_add(finish, "")
        threading.Thread(target=submit, daemon=True).start()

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
        self.foot.set_text(f"双端成功率要求两个入口同轮通过。P90 统计成功请求的耗时。{spec.description}")

    def refresh(self):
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
            notice = self.detail_notice if self.detail_node else self.notice
            notice.set_text("暂时无法读取检测状态，将自动重试。")
            notice.show()
            return True
        set_mode(prefs["theme"])
        self.display_target(preset)
        self.claude_report = report if preset == "claude" else {}
        self.detail_button.set_visible(preset == "claude")
        self.pick.set_visible(bool(report.get("table")))
        if self.detail_node:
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
        self.check.set_sensitive(self.pending_target is None and not (pending or submitting or full_scan))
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
            source = (f"已汇总 {self.management.count} 份独立订阅" if imported else self.rail_mode.get_text())
            self.home.sync(other_reports, source, scheduled, not paused, job, imported)
        if self.stack.get_visible_child_name() == "settings":
            self.settings_page.sync(prefs, scheduled, not paused, self.rail_mode.get_text(),
                                    preset, report, self.settings_error)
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
        self.current.set_tooltip_text(node)
        count, total = report.get("full_ok"), report.get("last_full_count")
        self.pass_count.set_text(f"全检通过 {count} / {total}" if count is not None and total else "等待全检")
        self.pass_count.set_tooltip_text(f"最近全检　{clock(report.get('last_full'))}")
        checked = report.get("checked")
        last = time.localtime(checked) if checked else None
        same_day = bool(last and last[:3] == time.localtime()[:3])
        self.last_check.set_text("最近检测　" + (time.strftime("%H:%M" if same_day else "%m-%d %H:%M", last) if last else "—"))
        self.last_check.set_tooltip_text(clock(checked))
        reason = report.get("reason")
        hold = report.get("manual_until", 0)
        if hold > time.time():
            reason = f"保留手动选线至 {clock(hold)}"
        if not reason and not node and not (running or pending or submitting):
            reason = "点击“开始检测”生成此目标的线路排名。"
        backup = report.get("standby") if time.time() - (checked or 0) <= route_tool.ranking.PAIR_GAP_SECONDS else None
        self.backup.set_text(backup or "待确认")
        self.backup.set_tooltip_text(backup or "本轮尚无近期复核达标的备用线路记录。")
        self.decision.set_text(reason or "")
        self.decision.set_visible(bool(reason))
        message = self.action_error
        if not message and pending:
            target = PRESETS[preset].title
            message = f"已为 {target} 排队全检。"
            if paused:
                message += " 自动优选已暂停，本次只记录结果。"
        if not message and error:
            message = f"上次检测未完成（{clock(error.get('ts'))}）　{error.get('message', '')}"
        self.notice.set_text(message)
        self.notice.set_visible(bool(message))
        self.bar.set_visible(bool(job))
        if job:
            total = job.get("total", 0)
            count = job.get("done", 0)
            spec = PRESETS.get(job_preset)
            name = spec.title if spec else "其他目标"
            text = f"{name}　{job.get('phase', '检测中')}"
            if total:
                self.bar.set_fraction(min(1, count / total))
                unit = "条线路" if job.get("phase") == "全量检测" else "轮"
                text += f"　{count} / {total} {unit}"
            else:
                self.bar.pulse()
            self.bar.set_text(text)
        preview = running and not report.get("table") and job.get("line_count") is not None
        self.ranking_title.set_text("最近测完的线路" if preview else "线路排名")
        if preview:
            self.pass_count.set_text("完成后显示完整排名")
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
        elif preset == "claude":
            self.detail_button.set_sensitive(bool(self.selected_claude_node()))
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
            rate = row.get("rate")
            g, a = row.get("gemini"), row.get("antigravity")
            desc = error_text(row["error"]) if row.get("error") else status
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

    def pick_route(self, *_):
        model, active = self.tree.get_selection().get_selected()
        node = model[active][0] if active is not None else None
        if node not in self.pick_rows or self.pick_busy or self.pending_target is not None:
            return
        signature = self.pick_rows[node]
        context = self.pick_context
        generation = route_tool.selection()
        self.pick_busy = True
        self.pick.set_sensitive(False)
        self.action_error = "正在应用手动选线…"
        self.refresh()

        def finish(message):
            self.pick_busy = False
            self.action_error = message
            self.refresh()
            self.show_detail(self.tree.get_selection())
            return False

        def run():
            try:
                route_tool.select_node(node, generation, context, signature)
                message = ""
            except (RuntimeError, ValueError, OSError) as err:
                message = str(err) if isinstance(err, route_tool.control.ControlError) else "切换未确认，请检查线路状态。"
            GLib.idle_add(finish, message)
        threading.Thread(target=run, daemon=True).start()

    def show_detail(self, selection):
        model, active = selection.get_selected()
        name = model[active][0] if active is not None else None
        self.pick.set_sensitive(not self.pick_busy and self.pending_target is None and name in self.pick_rows)
        self.detail.set_text(f"{name}　{self.details.get(name, '')}" if name else "")
        self.detail.set_visible(bool(name))
        self.detail_button.set_sensitive(bool(self.selected_claude_node()))


def show():
    GLib.set_application_name("AI 线路优选")
    GLib.set_prgname("local.gemini.RouteMonitor")
    Gdk.set_program_class("local.gemini.RouteMonitor")
    app = Gtk.Application(application_id="local.gemini.RouteMonitor")
    def activate(application):
        window = application.get_active_window()
        if window is None:
            window = RouteWindow(application)
            window.show_all()
            window.navigate("home")
            window.show_detail(window.tree.get_selection())
        window.present()
    app.connect("activate", activate)
    return app.run([])
