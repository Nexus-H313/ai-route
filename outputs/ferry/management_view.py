"""Always accessible subscription and application proxy pages for the desktop window."""

from datetime import date
from gi.repository import Gdk, GLib, GObject, Gtk, Pango

import control


def format_bytes(size):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if size < 1024 or unit == "EiB":
            return f"{size:.1f}".rstrip("0").rstrip(".") + " " + unit
        size /= 1024


def quota_summary(usage):
    total = usage.get("total")
    used = usage["upload"] + usage["download"] if "upload" in usage and "download" in usage else None
    remaining = max(total - used, 0) if total and used is not None else usage.get("remaining")
    parts = []
    if used is not None:
        parts.append("已用 " + format_bytes(used))
    elif "upload" in usage:
        parts.append("已上传 " + format_bytes(usage["upload"]))
    elif "download" in usage:
        parts.append("已下载 " + format_bytes(usage["download"]))
    if total:
        parts.append("总额 " + format_bytes(total))
    if remaining is not None:
        parts.append("剩余 " + format_bytes(remaining))
    if not parts:
        parts.append("流量额度未提供")
    fraction = None
    if total and (used is not None or remaining is not None):
        fraction = min(1.0, max(0.0, (used if used is not None else total - remaining) / total))
    expire = usage.get("expire")
    reset_day = usage.get("reset_day")
    if expire == 0:
        expiry = "长期有效"
    else:
        day = date.fromtimestamp(expire).isoformat() if expire is not None else usage.get("expires_on")
        if day:
            expiry = "到期日 " + day
        elif isinstance(reset_day, int) and 1 <= reset_day <= 31:
            expiry = f"每月 {reset_day} 日重置流量"
        else:
            expiry = "有效期未提供"
    return " · ".join(parts), expiry, fraction


def style(widget, name):
    widget.get_style_context().add_class(name)
    return widget


def text(value="", css=None):
    widget = Gtk.Label(label=value, xalign=0)
    widget.set_line_wrap(True)
    if css:
        style(widget, css)
    return widget


def button(title, callback, primary=False):
    widget = style(Gtk.Button(label=title), "route-primary" if primary else "route-secondary")
    widget.set_valign(Gtk.Align.CENTER)
    widget.connect("clicked", callback)
    return widget


def card():
    return style(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14), "panel-pad")


def page(title, body_type=Gtk.Box):
    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    body = body_type(orientation=Gtk.Orientation.VERTICAL, spacing=16, border_width=20)
    body.pack_start(text(title, "route-page-title"), False, False, 0)
    scroll.add(body)
    return scroll, body


class ProxyContent(Gtk.Box):
    def do_get_preferred_width(self):
        # Request the single-column minimum even when resizing from a wide layout.
        minimum, _ = Gtk.Box.do_get_preferred_width(self)
        return min(minimum, 380), 1020


class NodePicker(Gtk.MenuButton):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, *, include_default=True, empty_label="当前节点", accessible_name="内核复测节点"):
        super().__init__()
        self.include_default = include_default
        self.empty_label = empty_label
        self.names = ()
        self.node = ""
        self.caption = Gtk.Label(label=empty_label, xalign=0)
        self.caption.set_ellipsize(Pango.EllipsizeMode.END)
        self.caption.set_max_width_chars(16)
        self.caption.set_width_chars(16)
        contents = Gtk.Box(spacing=8)
        contents.pack_start(self.caption, True, True, 0)
        contents.pack_end(Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.MENU), False, False, 0)
        self.add(contents)
        self.get_accessible().set_name(accessible_name)

        self.menu = Gtk.Popover()
        self.menu.set_position(Gtk.PositionType.BOTTOM)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, border_width=8)
        self.search = Gtk.SearchEntry(placeholder_text="搜索节点名称")
        self.search.get_accessible().set_name("搜索节点")
        box.pack_start(self.search, False, False, 0)
        self.store = Gtk.ListStore(str, str)
        if self.include_default:
            self.store.append(("", self.empty_label))
        self.matches = self.store.filter_new()
        self.query = ""
        self.matches.set_visible_func(lambda model, row, _: self.query in model[row][1].casefold())
        self.list = Gtk.TreeView(model=self.matches, headers_visible=False, enable_search=False)
        self.list.get_accessible().set_name("复测节点列表")
        cell = Gtk.CellRendererText(xpad=8, ypad=6, ellipsize=Pango.EllipsizeMode.END)
        column = Gtk.TreeViewColumn("节点", cell, text=1)
        column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        column.set_expand(True)
        self.list.append_column(column)
        self.list.set_activate_on_single_click(True)
        self.list.connect("row-activated", lambda _, path, col: self.choose(path))
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_propagate_natural_height(True)
        self.scroll.set_max_content_height(224)
        self.scroll.add(self.list)
        box.pack_start(self.scroll, True, True, 0)
        self.empty = text("没有匹配的节点", "route-kicker")
        self.empty.set_margin_top(8)
        self.empty.set_margin_bottom(8)
        box.pack_start(self.empty, False, False, 0)
        self.menu.add(box)
        box.show_all()
        self.empty.hide()
        self.set_popover(self.menu)
        self.menu.connect("show", self.opened)
        self.search.connect("changed", self.filter_nodes)
        self.search.connect("activate", self.choose_from_search)
        self.search.connect("key-press-event", self.search_key)
        self.search.connect("stop-search", lambda *_: self.menu.popdown())

    def get_active_id(self):
        return self.node

    def set_active_id(self, node):
        if node and node not in self.names:
            return False
        if not node and not self.include_default and self.names:
            node = self.names[0]
        if node != self.node:
            self.node = node
            self.caption.set_text(node or self.empty_label)
            self.set_tooltip_text(node or ("使用所选服务的当前节点" if self.include_default else self.empty_label))
            self.emit("changed")
        return True

    def set_nodes(self, names):
        names = tuple(names)
        if names == self.names:
            return
        self.names = names
        self.store.clear()
        if self.include_default:
            self.store.append(("", self.empty_label))
        for name in names:
            self.store.append((name, name))
        if self.node not in names:
            self.set_active_id("" if self.include_default else (names[0] if names else ""))
        self.select_match(self.node)

    def select_match(self, node):
        row = next((row for row in self.matches if row[0] == node), None)
        if row is None and len(self.matches):
            row = self.matches[0]
        self.scroll.set_visible(row is not None)
        self.empty.set_visible(row is None)
        if row is not None:
            path = row.path
            self.list.set_cursor(path)
            self.list.scroll_to_cell(path, None, True, .5, 0)

    def opened(self, *_):
        top = self.get_toplevel()
        self.scroll.set_max_content_height(max(80, min(224, top.get_allocated_height() // 3)))
        self.menu.get_child().set_size_request(min(304, max(140, top.get_allocated_width()-64)), -1)
        self.search.set_text("")
        self.select_match(self.node)
        GLib.idle_add(self.focus_search)

    def focus_search(self):
        if self.menu.get_mapped():
            self.search.grab_focus()
        return False

    def filter_nodes(self, *_):
        self.query = self.search.get_text().strip().casefold()
        self.matches.refilter()
        self.select_match(self.node)

    def choose(self, path):
        self.set_active_id(self.matches[path][0])
        self.menu.popdown()

    def choose_from_search(self, *_):
        model, row = self.list.get_selection().get_selected()
        if row is not None:
            self.choose(model.get_path(row))

    def search_key(self, _, event):
        if event.keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down) and len(self.matches):
            self.list.grab_focus()
            return True
        return False


def feedback_label():
    label = text("", "route-muted")
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_no_show_all(True)
    label.connect("notify::label", lambda widget, _: widget.set_visible(bool(widget.get_text())))
    return label


class ManagementView:
    def __init__(self, change_source, remove_source, core_action, desktop_action):
        self.change_source = change_source
        self.remove_source = remove_source
        self.desktop_action = desktop_action
        self.busy = False
        self.refreshing = set()
        self.toggling = set()
        self.row_actions = {}
        self.row_toggles = {}
        self.row_enabled = {}
        self._syncing_sources = False
        self._client_issues_sig = None
        self.sources_page, body = page("订阅管理")
        add = card()
        add_head = Gtk.Box(spacing=10)
        add_head.pack_start(text("添加订阅", "route-title"), True, True, 0)
        self.from_clash = button("从 Clash Verge 选择", self.choose_clash_sources)
        self.from_clash.set_tooltip_text("手动选择本机 Clash Verge 中的远程订阅。")
        add_head.pack_end(self.from_clash,False,False,0)
        add.pack_start(add_head, False, False, 0)
        self.name = Gtk.Entry(placeholder_text="订阅名称（可选）", max_length=40)
        self.link = Gtk.Entry(placeholder_text="粘贴 Clash / Mihomo 订阅链接", visibility=False)
        self.name.get_accessible().set_name("订阅名称")
        self.link.get_accessible().set_name("订阅链接")
        add.pack_start(self.name, False, False, 0)
        form = Gtk.Box(spacing=8)
        form.pack_start(self.link, True, True, 0)
        self.add = button("添加订阅", self.submit, primary=True)
        self.link.connect("changed", lambda *_: self.sync_actions())
        self.link.connect("activate", self.submit)
        form.pack_start(self.add, False, False, 0)
        self.methods = Gtk.Stack()
        self.methods.set_vhomogeneous(False)
        switcher = Gtk.StackSwitcher(stack=self.methods, halign=Gtk.Align.START)
        self.methods.add_titled(form, "url", "URL")
        self.file_button = button("选择 YAML 配置文件", lambda *_: self.choose_file(False))
        self.methods.add_titled(self.file_button, "file", "文件")
        qr = Gtk.Box(spacing=8)
        self.image_button = button("选择二维码图片", lambda *_: self.choose_file(True))
        self.camera_button = button("摄像头扫码", self.from_camera)
        qr.pack_start(self.image_button, False, False, 0)
        qr.pack_start(self.camera_button, False, False, 0)
        self.methods.add_titled(qr, "qr", "二维码")
        add.pack_start(switcher, False, False, 0)
        add.pack_start(self.methods, False, False, 0)
        body.pack_start(add, False, False, 0)

        group = card()
        heading = Gtk.Box(spacing=10)
        self.summary = text("已添加的订阅", "route-title")
        heading.pack_start(self.summary, True, True, 0)
        self.update = button("更新全部", lambda *_: change_source("refresh"))
        heading.pack_end(self.update, False, False, 0)
        group.pack_start(heading, False, False, 0)
        self.rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        group.pack_start(self.rows, False, False, 0)
        body.pack_start(group, False, False, 0)
        self.feedback = feedback_label()
        body.pack_start(self.feedback, False, False, 0)
        self.count = 0
        self.sync_actions()

        self.proxy_page, body = page("本地代理", ProxyContent)
        body.set_halign(Gtk.Align.CENTER)
        self.proxy_columns = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        body.pack_start(self.proxy_columns, False, False, 0)
        network = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        runtime = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for column in (network, runtime):
            self.proxy_columns.pack_start(column, True, True, 0)
        self.layout_idle = 0
        self.proxy_page.connect("size-allocate", self.proxy_layout)
        self.proxy_page.connect("destroy", self.cancel_layout)

        endpoint = card()
        endpoint.pack_start(text("接入地址", "route-title"), False, False, 0)
        address_row = Gtk.Box(spacing=12)
        self.address = text("", "route-hero-title")
        self.address.set_selectable(True)
        address_row.pack_start(self.address, False, False, 0)
        self.copy = button("复制地址", self.copy_address)
        address_row.pack_start(self.copy, False, False, 0)
        endpoint.pack_start(address_row, False, False, 0)
        self.proxy_mode = text("", "route-kicker")
        endpoint.pack_start(self.proxy_mode, False, False, 0)
        self.copy_feedback = feedback_label()
        endpoint.pack_start(self.copy_feedback, False, False, 0)
        network.pack_start(endpoint, False, False, 0)

        desktop = card()
        desktop.pack_start(text("系统代理与分流", "route-title"), False, False, 0)
        takeover_row = Gtk.Box(spacing=10)
        self.desktop_status = text("", "route-muted")
        takeover_row.pack_start(self.desktop_status, True, True, 0)
        self.takeover = button("接管 AI 连接", lambda *_: desktop_action("takeover"), primary=True)
        self.takeover.set_tooltip_text("启用系统级接管；已启用时立即检查。保留运行中的应用和会话。")
        takeover_row.pack_end(self.takeover, False, False, 0)
        desktop.pack_start(takeover_row, False, False, 0)
        desktop.pack_start(Gtk.Separator(), False, False, 0)
        self._syncing_follow = False
        self._follow_options = ()
        controls = Gtk.Box(spacing=10)
        controls.pack_start(text("非大陆流量"), False, False, 0)
        self.follow = Gtk.ComboBoxText()
        for key, label in (("gemini", "跟随 Gemini"), ("claude", "跟随 Claude"), ("openai", "跟随 GPT / Codex")):
            self.follow.append(key, label)
        self.follow.get_accessible().set_name("非大陆普通流量分流方式")
        self.follow.set_tooltip_text("大陆和局域网直连；非大陆普通流量可跟随某个 AI 服务，也可独立走低倍率、指定订阅或单个节点。")
        self.follow_handler = self.follow.connect("changed", self._on_follow_changed)
        controls.pack_start(self.follow, False, False, 0)
        desktop.pack_start(controls, False, False, 0)
        self.follow_node_row = Gtk.Box(spacing=10)
        self.follow_node_row.pack_start(text("普通流量节点"), False, False, 0)
        self.follow_node = NodePicker(include_default=False, empty_label="选择节点", accessible_name="普通流量指定节点")
        self.follow_node_handler = self.follow_node.connect("changed", self._on_follow_node_changed)
        self.follow_node_row.pack_start(self.follow_node, False, False, 0)
        self.follow_node_row.show_all()
        self.follow_node_row.set_no_show_all(True)
        self.follow_node_row.hide()
        desktop.pack_start(self.follow_node_row, False, False, 0)
        self.follow_hint = text("大陆和局域网直连，其他普通流量跟随所选 AI 服务的当前线路。", "route-kicker")
        desktop.pack_start(self.follow_hint, False, False, 0)
        self.desktop_busy = False
        self.client_alerts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.client_alerts.set_no_show_all(True)
        self.client_alerts.set_visible(False)
        desktop.pack_start(self.client_alerts, False, False, 0)
        self.desktop_feedback = feedback_label()
        desktop.pack_start(self.desktop_feedback, False, False, 0)
        network.pack_start(desktop, False, False, 0)

        core = card()
        heading = Gtk.Box(spacing=8)
        heading.pack_start(text("代理内核", "route-title"), False, False, 0)
        self.engine_label = text("", "route-chip")
        heading.pack_start(self.engine_label, False, False, 0)
        core.pack_start(heading, False, False, 0)
        self.core_status = text("", "route-muted")
        core.pack_start(self.core_status, False, False, 0)
        self.core_preset = Gtk.ComboBoxText()
        for key, label in (("gemini","Gemini"), ("claude","Claude"), ("openai","GPT / Codex")):
            self.core_preset.append(key, label)
        self.core_preset.set_active(0)
        self.core_preset.get_accessible().set_name("内核复测目标")
        self.core_node = NodePicker()
        selectors = Gtk.Box(spacing=12)
        for title, widget in (("复测服务", self.core_preset), ("复测节点", self.core_node)):
            field = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            field.pack_start(text(title, "route-kicker"), False, False, 0)
            field.pack_start(widget, False, False, 0)
            selectors.pack_start(field, False, False, 0)
        core.pack_start(selectors, False, False, 0)
        actions = Gtk.Box(spacing=6)
        self.core_compare = button("双内核复测", lambda *_:core_action("compare"))
        self.core_use = button("手动接管", lambda *_:core_action("use"))
        self.core_restore = button("恢复 Mihomo", lambda *_:core_action("restore"))
        for widget in (self.core_compare, self.core_use, self.core_restore):
            actions.pack_start(widget, False, False, 0)
        core.pack_start(actions, False, False, 0)
        self.reconnect_notice = text("切换内核会断开当前连接。", "route-kicker")
        self.reconnect_notice.set_no_show_all(True)
        core.pack_start(self.reconnect_notice, False, False, 0)
        self.core_result = feedback_label()
        self.core_result.set_selectable(True)
        for selector in (self.core_preset, self.core_node):
            selector.connect("changed", lambda *_: self.core_result.set_text(""))
        core.pack_start(self.core_result, False, False, 0)
        runtime.pack_start(core, False, False, 0)
        self.core_busy = False

    def proxy_layout(self, _, allocation):
        wide = allocation.width >= 884
        if wide != self.proxy_columns.get_homogeneous() and not self.layout_idle:
            # Changing the child layout inside size-allocate leaves its old geometry
            # on screen until another resize. Use the final viewport width next frame.
            self.layout_idle = GLib.idle_add(self.apply_layout)

    def apply_layout(self):
        self.layout_idle = 0
        wide = self.proxy_page.get_allocated_width() >= 884
        self.proxy_columns.set_orientation(Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL)
        self.proxy_columns.set_homogeneous(wide)
        return False

    def cancel_layout(self, *_):
        if self.layout_idle:
            GLib.source_remove(self.layout_idle)
            self.layout_idle = 0

    def choose_file(self, qr):
        dialog = Gtk.FileChooserDialog(title="选择二维码图片" if qr else "选择 YAML 配置文件",
                                       transient_for=self.sources_page.get_toplevel(), modal=True,
                                       action=Gtk.FileChooserAction.OPEN)
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        dialog.add_button("导入", Gtk.ResponseType.OK)
        filters = Gtk.FileFilter()
        filters.set_name("PNG / JPEG 图片" if qr else "YAML 配置")
        for pattern in (("*.png","*.jpg","*.jpeg") if qr else ("*.yaml","*.yml")):
            filters.add_pattern(pattern)
            filters.add_pattern(pattern.upper())
        dialog.add_filter(filters)
        all_files = Gtk.FileFilter()
        all_files.set_name("全部文件")
        all_files.add_pattern("*")
        dialog.add_filter(all_files)
        try:
            path = dialog.get_filename() if dialog.run() == Gtk.ResponseType.OK else None
        finally:
            dialog.destroy()
        if path:
            self.change_source("import-qr" if qr else "import-file", path, self.name.get_text().strip() or None)

    def from_camera(self, *_):
        import qr_import
        try:
            url = qr_import.scan_camera(self.sources_page.get_toplevel())
        except control.ControlError as err:
            self.feedback.set_text(str(err))
            return
        if url:
            self.change_source("import", url, self.name.get_text().strip() or None)

    def choose_clash_sources(self, *_):
        try:
            sources = control.clash_sources()
        except (control.ControlError, OSError):
            sources = []
        if not sources:
            self.feedback.set_text("未找到 Clash 远程订阅，请在上方粘贴链接。")
            return
        dialog = Gtk.Dialog(title="选择 Clash 订阅", transient_for=self.sources_page.get_toplevel(), modal=True)
        dialog.set_default_size(400, 240)
        dialog.add_button("取消", Gtk.ResponseType.CANCEL)
        ok = dialog.add_button("导入所选", Gtk.ResponseType.OK)
        root = dialog.get_content_area()
        root.set_border_width(14)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER,Gtk.PolicyType.AUTOMATIC)
        root.pack_start(scroller,True,True,0)
        items = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=6)
        scroller.add(items)
        choices = {}
        for source in sources:
            name = source.name + ("　· 当前使用" if source.active else "")
            toggle = Gtk.CheckButton(label=name)
            choices[source.key] = toggle
            toggle.set_active(source.active)
            toggle.connect("toggled", lambda *_: ok.set_sensitive(any(w.get_active() for w in choices.values())))
            items.pack_start(toggle,False,False,0)
        ok.set_sensitive(any(w.get_active() for w in choices.values()))
        dialog.show_all()
        response = dialog.run()
        selected = [key for key,w in choices.items() if w.get_active()]
        dialog.destroy()
        if response == Gtk.ResponseType.OK and selected:
            self.change_source("import-clash-list", selected, None)

    def sync_actions(self):
        self.add.set_sensitive(not self.busy and bool(self.link.get_text().strip()))
        self.update.set_sensitive(not self.busy and not self.refreshing and self.count > 0)
        self.update.set_label("更新中…" if None in self.refreshing else "更新全部")
        for w in (self.file_button, self.image_button, self.camera_button, self.from_clash):
            w.set_sensitive(not self.busy)
        for name, (refresh, remove) in self.row_actions.items():
            pending_refresh = None in self.refreshing or name in self.refreshing
            pending_toggle = name in self.toggling
            pending = pending_refresh or pending_toggle
            refresh.set_label("更新中…" if pending_refresh else "更新")
            refresh.set_sensitive(not self.busy and not pending)
            remove.set_sensitive(not self.busy and not pending)
            toggle = self.row_toggles.get(name)
            if toggle is not None:
                toggle.set_sensitive(not self.busy and not pending)
                toggle.set_tooltip_text("参与选线：关闭后保留订阅记录，但不参与测速与自动选线")

    def submit(self, *_):
        if self.add.get_sensitive():
            self.change_source("import", self.link.get_text().strip(), self.name.get_text().strip() or None)

    def set_sources(self, records):
        normalized = [
            (item[0], item[1], item[2], bool(item[3]) if len(item) > 3 else True)
            for item in records
        ]
        self.count = len(normalized)
        paused_count = sum(1 for _, _, _, active in normalized if not active)
        summary = f"已添加的订阅 · {self.count}"
        if paused_count:
            summary += f"（已手动暂停 {paused_count} 份）"
        self.summary.set_text(summary)
        self.row_actions.clear()
        self.row_toggles.clear()
        self.row_enabled.clear()
        for child in self.rows.get_children():
            child.destroy()
        self._syncing_sources = True
        try:
            for i, (name, detail, usage, active) in enumerate(normalized):
                if i:
                    self.rows.pack_start(Gtk.Separator(), False, False, 0)
                row = Gtk.Box(spacing=8)
                col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                title = text(name, "route-nav-name")
                title.set_line_wrap(False)
                title.set_ellipsize(Pango.EllipsizeMode.END)
                col.pack_start(title, False, False, 0)
                quota, expiry, fraction = quota_summary(usage)
                col.pack_start(text(quota, "route-muted"), False, False, 0)
                if fraction is not None:
                    bar = style(Gtk.ProgressBar(fraction=fraction), "route-progress")
                    bar.get_accessible().set_name(f"{name} 已用流量占比")
                    bar.set_tooltip_text(f"已用 {fraction:.1%}")
                    col.pack_start(bar, False, False, 0)
                col.pack_start(text(expiry + " · " + detail, "route-kicker"), False, False, 0)
                row.pack_start(col, True, True, 0)
                toggle_box = Gtk.Box(spacing=6)
                toggle_box.set_valign(Gtk.Align.CENTER)
                toggle_box.set_margin_end(4)
                toggle_label = text("参与选线", "route-kicker")
                toggle_label.set_line_wrap(False)
                toggle_label.set_valign(Gtk.Align.CENTER)
                toggle = Gtk.Switch(valign=Gtk.Align.CENTER)
                toggle.set_active(active)
                toggle.get_accessible().set_name(f"{name} 参与选线")
                toggle.connect("notify::active", lambda w, _, n=name: self._toggle_source(n, w.get_active()))
                toggle_box.pack_start(toggle_label, False, False, 0)
                toggle_box.pack_start(toggle, False, False, 0)
                refresh = button("更新", lambda _, n=name: self.change_source("refresh", None, n))
                remove = button("移除", lambda _, n=name: self.remove_source(n))
                self.row_actions[name] = (refresh, remove)
                self.row_toggles[name] = toggle
                self.row_enabled[name] = active
                row.pack_start(toggle_box, False, False, 0)
                row.pack_start(refresh, False, False, 0)
                row.pack_start(remove, False, False, 0)
                self.rows.pack_start(row, False, False, 0)
            if not normalized:
                self.rows.pack_start(text("暂无订阅", "route-muted"), False, False, 0)
            self.rows.show_all()
        finally:
            self._syncing_sources = False
        self.sync_actions()

    def _toggle_source(self, name, enabled):
        if self._syncing_sources or self.busy:
            return
        if self.row_enabled.get(name) == bool(enabled):
            return
        if not enabled and not any(v for n, v in self.row_enabled.items() if n != name):
            toggle = self.row_toggles.get(name)
            if toggle is not None:
                self._syncing_sources = True
                try:
                    toggle.set_active(True)
                    toggle.set_state(True)
                finally:
                    self._syncing_sources = False
            self.feedback.set_text("至少需要保留一份参与选线的订阅；如需暂停代理请点击右上角「停止代理」。")
            return
        self.row_enabled[name] = bool(enabled)
        self.change_source("enable" if enabled else "disable", None, name)

    def _on_follow_changed(self, widget):
        if self._syncing_follow:
            return
        key = widget.get_active_id()
        if not key:
            return
        if key == "node":
            self.follow_node_row.show()
            target = self.follow_node.get_active_id() or (self.follow_node.names[0] if self.follow_node.names else "")
            if target:
                self._syncing_follow = True
                try:
                    self.follow_node.set_active_id(target)
                finally:
                    self._syncing_follow = False
                self.desktop_action("follow", "node:" + target)
        else:
            self.follow_node_row.hide()
            self.desktop_action("follow", key)

    def _on_follow_node_changed(self, widget):
        if self._syncing_follow or self.follow.get_active_id() != "node":
            return
        target = widget.get_active_id()
        if target:
            self.desktop_action("follow", "node:" + target)

    def set_follow_state(self, options, node_names, current_follow, sensitive):
        options = tuple(options)
        mode = "node" if isinstance(current_follow, str) and current_follow.startswith("node:") else current_follow
        node_target = current_follow[5:] if mode == "node" else ""
        self._syncing_follow = True
        try:
            if options != self._follow_options:
                self._follow_options = options
                self.follow.remove_all()
                for key, label in options:
                    self.follow.append(key, label)
            valid_keys = {k for k, _ in options}
            if mode not in valid_keys:
                mode = "gemini"
            if self.follow.get_active_id() != mode:
                self.follow.set_active_id(mode)
            self.follow_node.set_nodes(node_names)
            if node_target and node_target in self.follow_node.names:
                self.follow_node.set_active_id(node_target)
            if mode == "node" and node_names:
                self.follow_node_row.show()
            else:
                self.follow_node_row.hide()
            self.follow.set_sensitive(sensitive)
            self.follow_node.set_sensitive(sensitive and bool(node_names))
            if mode == "low_cost":
                hint = "自动在可用低倍率节点中择优并故障切换，与 AI 专线分开计费。"
            elif isinstance(mode, str) and mode.startswith("source:"):
                hint = "自动在该订阅内择优并故障切换；即使该订阅暂停了 AI 选线仍可单独用于普通流量。"
            elif mode == "node":
                hint = "非大陆普通流量固定走所选节点，AI 服务仍按各自独立线路运行。"
            else:
                hint = "大陆和局域网直连，其他普通流量跟随所选 AI 服务的当前线路。"
            self.follow_hint.set_text(hint)
        finally:
            self._syncing_follow = False

    def set_core_nodes(self, nodes):
        self.core_node.set_nodes(node["name"] for node in nodes)

    def set_proxy(self, enabled, available, address):
        self.proxy_mode.set_text("独立订阅 · HTTP / SOCKS5" if enabled else "独立订阅 · 尚未启用")
        self.address.set_text(address)
        self.copy.set_sensitive(available)

    def set_client_issues(self, issues, busy=False):
        sig = (
            bool(busy),
            tuple((i["app_id"], i["summary"], bool(i.get("wrapper_warning"))) for i in issues),
        )
        if sig == self._client_issues_sig:
            return
        self._client_issues_sig = sig
        for child in self.client_alerts.get_children():
            child.destroy()
        for issue in issues:
            row = style(Gtk.Box(spacing=10), "route-warning")
            label = text(issue["summary"])
            row.pack_start(label, True, True, 0)
            if not issue.get("wrapper_warning"):
                app_id = issue["app_id"]
                btn = button(
                    f"带代理重启 {issue['label']}",
                    lambda _, aid=app_id: self.desktop_action("restart-client", aid),
                )
                btn.set_valign(Gtk.Align.CENTER)
                btn.set_sensitive(not busy)
                row.pack_end(btn, False, False, 0)
            row.show_all()
            self.client_alerts.pack_start(row, False, False, 0)
        self.client_alerts.set_visible(bool(issues))

    def copy_address(self, *_):
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(self.address.get_text(), -1)
        self.copy_feedback.set_text("已复制代理地址。")
