"""Always accessible subscription and application proxy pages for the desktop window."""

from gi.repository import Gdk, Gtk, Pango

import control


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
    def __init__(self, change_source, remove_source, launch, go_sources):
        self.change_source = change_source
        self.remove_source = remove_source
        self.busy = False
        self.sources_page, body = page("订阅管理")
        add = card()
        add_head = Gtk.Box(spacing=10)
        add_head.pack_start(text("添加订阅", "route-title"), True, True, 0)
        self.from_clash = button("从 Clash 导入", self.choose_clash_sources)
        self.from_clash.set_tooltip_text("选择一份或多份本机 Clash 订阅。")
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
        add.pack_start(form, False, False, 0)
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
        self.update.set_sensitive(not self.busy and self.count > 0)
        for w in (self.rows, self.name, self.link, self.from_clash):
            w.set_sensitive(not self.busy)

    def submit(self, *_):
        if self.add.get_sensitive():
            self.change_source("import", self.link.get_text().strip(), self.name.get_text().strip() or None)

    def set_sources(self, records):
        self.count = len(records)
        self.summary.set_text(f"已添加的订阅 · {self.count}")
        for child in self.rows.get_children():
            child.destroy()
        for i, (name, detail) in enumerate(records):
            if i:
                self.rows.pack_start(Gtk.Separator(), False, False, 0)
            row = Gtk.Box(spacing=8)
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            title = text(name, "route-nav-name")
            title.set_line_wrap(False)
            title.set_ellipsize(Pango.EllipsizeMode.END)
            col.pack_start(title, False, False, 0)
            col.pack_start(text(detail, "route-kicker"), False, False, 0)
            row.pack_start(col, True, True, 0)
            row.pack_start(button("更新", lambda _, n=name: self.change_source("refresh", None, n)), False, False, 0)
            row.pack_start(button("移除", lambda _, n=name: self.remove_source(n)), False, False, 0)
            self.rows.pack_start(row, False, False, 0)
        if not records:
            self.rows.pack_start(text("还没有独立订阅。添加第一份后即可在此管理节点来源。", "route-muted"), False, False, 0)
        self.rows.show_all()
        self.sync_actions()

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
