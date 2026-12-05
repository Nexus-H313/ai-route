"""Always accessible subscription and application proxy pages for the desktop window."""

from datetime import date
from gi.repository import Gdk, Gtk, Pango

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
    if expire == 0:
        expiry = "长期有效"
    else:
        day = date.fromtimestamp(expire).isoformat() if expire is not None else usage.get("expires_on")
        expiry = "到期日 " + day if day else "有效期未提供"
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


def page(title):
    scroll = Gtk.ScrolledWindow()
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, border_width=20)
    body.pack_start(text(title, "route-page-title"), False, False, 0)
    scroll.add(body)
    return scroll, body


class ManagementView:
    def __init__(self, change_source, remove_source, launch, go_sources, core_action, desktop_action):
        self.change_source = change_source
        self.remove_source = remove_source
        self.busy = False
        self.refreshing = set()
        self.row_actions = {}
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
        self.add = button("添加并检测", self.submit, primary=True)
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
        self.feedback = text("", "route-muted")
        body.pack_start(self.feedback, False, False, 0)
        self.count = 0
        self.sync_actions()

        self.proxy_page, body = page("本地代理")
        endpoint = card()
        endpoint.pack_start(text("接入地址", "route-title"), False, False, 0)
        self.proxy_mode = text("", "route-muted")
        endpoint.pack_start(self.proxy_mode, False, False, 0)
        address_row = Gtk.Box(spacing=12)
        self.address = text("", "route-hero-title")
        self.address.set_selectable(True)
        address_row.pack_start(self.address, True, True, 0)
        self.copy = button("复制地址", self.copy_address)
        address_row.pack_end(self.copy, False, False, 0)
        endpoint.pack_start(address_row, False, False, 0)
        body.pack_start(endpoint, False, False, 0)
        desktop = card()
        desktop.pack_start(text("系统代理与分流", "route-title"), False, False, 0)
        self.desktop_status = text("", "route-muted")
        desktop.pack_start(self.desktop_status, False, False, 0)
        controls = Gtk.Box(spacing=8)
        self.desktop_action = button("设为系统代理", lambda *_:desktop_action(self.desktop_command))
        controls.pack_start(self.desktop_action, False, False, 0)
        controls.pack_start(text("非大陆流量跟随"), False, False, 0)
        self.follow = Gtk.ComboBoxText()
        for key,label in (("openai","GPT / Codex"),("claude","Claude"),("gemini","Gemini")):
            self.follow.append(key,label)
        self.follow.get_accessible().set_name("非大陆流量跟随的 AI 线路")
        self.follow_handler = self.follow.connect("changed", lambda w:desktop_action("follow",w.get_active_id()))
        controls.pack_start(self.follow, False, False, 0)
        desktop.pack_start(controls, False, False, 0)
        self.desktop_command = "on"
        self.desktop_busy = False
        self.desktop_feedback = text("", "route-muted")
        desktop.pack_start(self.desktop_feedback, False, False, 0)
        body.pack_start(desktop, False, False, 0)
        core = card()
        self.engine_label = text("代理内核", "route-title")
        core.pack_start(self.engine_label, False, False, 0)
        actions = Gtk.Box(spacing=8)
        self.core_preset = Gtk.ComboBoxText()
        for key, label in (("gemini","Gemini"), ("claude","Claude"), ("openai","GPT / Codex")):
            self.core_preset.append(key, label)
        self.core_preset.set_active(0)
        self.core_preset.get_accessible().set_name("内核复测目标")
        selectors = Gtk.Box(spacing=8)
        self.core_node = Gtk.ComboBoxText()
        self.core_node.get_accessible().set_name("内核复测节点")
        selectors.pack_start(self.core_preset, False, False, 0)
        selectors.pack_start(self.core_node, True, True, 0)
        core.pack_start(selectors, False, False, 0)
        self.core_compare = button("双内核复测", lambda *_:core_action("compare"))
        self.core_use = button("手动接管", lambda *_:core_action("use"))
        self.core_restore = button("恢复 Mihomo", lambda *_:core_action("restore"))
        for widget in (self.core_compare, self.core_use, self.core_restore):
            actions.pack_start(widget, False, False, 0)
        core.pack_start(actions, False, False, 0)
        self.core_status = text("", "route-muted")
        core.pack_start(self.core_status, False, False, 0)
        self.core_result = text("复测使用所选服务的当前节点。接管会重启本地代理，已有连接需要重连。", "route-muted")
        self.core_result.set_selectable(True)
        for selector in (self.core_preset, self.core_node):
            selector.connect("changed", lambda *_: self.core_result.set_text("请选择双内核复测。"))
        core.pack_start(self.core_result, False, False, 0)
        body.pack_start(core, False, False, 0)
        self.core_busy = False
        apps = card()
        apps.pack_start(text("Antigravity", "route-title"), False, False, 0)
        self.launch_hint = text("", "route-muted")
        apps.pack_start(self.launch_hint, False, False, 0)
        actions = Gtk.Box(spacing=8)
        self.launch = button("用此代理启动", launch, primary=True)
        actions.pack_start(self.launch, False, False, 0)
        actions.pack_start(button("管理订阅", go_sources), False, False, 0)
        apps.pack_start(actions, False, False, 0)
        body.pack_start(apps, False, False, 0)
        self.proxy_feedback = text("", "route-muted")
        body.pack_start(self.proxy_feedback, False, False, 0)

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
            pending = None in self.refreshing or name in self.refreshing
            refresh.set_label("更新中…" if pending else "更新")
            refresh.set_sensitive(not self.busy and not pending)
            remove.set_sensitive(not self.busy and not pending)

    def submit(self, *_):
        if self.add.get_sensitive():
            self.change_source("import", self.link.get_text().strip(), self.name.get_text().strip() or None)

    def set_sources(self, records):
        self.count = len(records)
        self.summary.set_text(f"已添加的订阅 · {self.count}")
        self.row_actions.clear()
        for child in self.rows.get_children():
            child.destroy()
        for i, (name, detail, usage) in enumerate(records):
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
            refresh = button("更新", lambda _, n=name: self.change_source("refresh", None, n))
            remove = button("移除", lambda _, n=name: self.remove_source(n))
            self.row_actions[name] = (refresh, remove)
            row.pack_start(refresh, False, False, 0)
            row.pack_start(remove, False, False, 0)
            self.rows.pack_start(row, False, False, 0)
        if not records:
            self.rows.pack_start(text("还没有独立订阅。添加第一份后即可在此管理节点来源。", "route-muted"), False, False, 0)
        self.rows.show_all()
        self.sync_actions()

    def set_core_nodes(self, nodes):
        previous = self.core_node.get_active_id()
        self.core_node.remove_all()
        self.core_node.append("", "当前节点")
        for node in nodes:
            self.core_node.append(node["name"], node["name"])
        if not previous or not self.core_node.set_active_id(previous):
            self.core_node.set_active(0)

    def set_proxy(self, enabled, available, address):
        self.proxy_mode.set_text("独立订阅 · HTTP / SOCKS5" if enabled else "独立订阅 · 尚未启用")
        self.address.set_text(address)
        self.copy.set_sensitive(available)
        self.launch.set_sensitive(available)
        self.launch_hint.set_text("先退出已打开的 Antigravity，再从此处启动。" if available else
                                  ("独立代理正在等待服务启动。" if enabled else "添加订阅后，可以从这里启动 Antigravity。"))

    def copy_address(self, *_):
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(self.address.get_text(), -1)
        self.proxy_feedback.set_text("已复制代理地址。")
