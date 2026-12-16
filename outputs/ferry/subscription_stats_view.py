"""Subscription comparison in the GTK workspace."""
from datetime import datetime
import sqlite3
import threading
import time

from gi.repository import GLib, Gtk, Pango

from management_view import card, format_bytes, style, text
import subscription
import subscription_stats as stats


def leaders(rows, key):
    if not rows:
        return []
    best = max(row[key] for row in rows)
    return [row["label"] for row in rows if row[key] == best]


class SubscriptionStatsView:
    def __init__(self):
        self.page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, border_width=18)
        head = Gtk.Box(spacing=12)
        head.pack_start(text("订阅统计", "route-page-title"), False, False, 0)
        self.mode = "sources"
        self.mode_tabs = {}
        segments = style(Gtk.Box(spacing=0), "settings-segments")
        segments.set_valign(Gtk.Align.CENTER)
        first = None
        for key, label in (("sources", "按订阅"), ("apps", "按应用")):
            tab = Gtk.RadioButton.new_with_label_from_widget(first, label)
            first = first or tab
            tab.set_mode(False)
            self.mode_tabs[key] = tab
            tab.connect("toggled", self.mode_changed, key)
            segments.pack_start(tab, False, False, 0)
        head.pack_end(segments, False, False, 0)
        self.page.pack_start(head, False, False, 0)

        bar = Gtk.Box(spacing=8)
        self.page.pack_start(bar, False, False, 0)
        self.days = self.choice(bar, "统计周期", (("1","今天"),("7","近 7 天"),("30","近 30 天")), "7")
        self.service = self.choice(bar, "服务范围", (("","全部服务"), *stats.SERVICES.items()), "")
        self.order = self.choice(bar, "排序", (("rate","按稳定性"),("connections","按连接数"),("bytes","按流量")), "rate")
        self.app_service = self.choice(bar, "应用流量范围", (("","全部流量"), *stats.APP_SCOPES.items()), "")
        self.app_service.set_no_show_all(True)
        self.app_service.hide()
        self.app_order = self.choice(bar, "应用排序",
                                     (("bytes","按总流量"),("download","按下载"),("upload","按上传"),("connections","按连接数")),
                                     "bytes")
        self.app_order.set_no_show_all(True)
        self.app_order.hide()

        summaries = Gtk.Box(spacing=10, homogeneous=True)
        self.page.pack_start(summaries, False, False, 0)
        self.card1_title, self.stable = self.summary(summaries, "检测成功率领先")
        self.card2_title, self.used = self.summary(summaries, "连接数最多")

        self.table_stack = Gtk.Stack()
        self.store = Gtk.ListStore(*([str] * 7))
        tree = Gtk.TreeView(model=self.store)
        for i, (title, width) in enumerate((("订阅",115),("双端成功率",100),("检测轮数",85),("检测节点",78),
                                             ("检测天数",80),("连接数",75),("代理流量",96))):
            cell = Gtk.CellRendererText(xpad=6, ypad=7, ellipsize=Pango.EllipsizeMode.END)
            if i >= 1:
                cell.set_property("xalign", 1.0)
            col = Gtk.TreeViewColumn(title, cell, text=i)
            col.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
            col.set_fixed_width(width)
            col.set_expand(i == 0)
            col.set_resizable(True)
            tree.append_column(col)
            if i == 1:
                col.get_button().set_tooltip_text("两个入口同轮成功的比例，先按节点、再按服务等权平均。"
                                                  "带 * 表示样本不足，每项服务至少需 10 轮才能参与领先比较。")
            elif i == 5:
                col.get_button().set_tooltip_text("按首次观测计数，短连接可能漏计。")
            elif i == 6:
                col.get_button().set_tooltip_text("已观测的上传和下载流量之和。")
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.add(tree)
        self.table_stack.add_named(scroll, "sources")

        self.app_store = Gtk.ListStore(*([str] * 6))
        app_tree = Gtk.TreeView(model=self.app_store)
        for i, (title, width) in enumerate((("应用",160),("总流量",105),("占比",74),("下载",100),("上传",96),("连接数",78))):
            cell = Gtk.CellRendererText(xpad=6, ypad=7, ellipsize=Pango.EllipsizeMode.END)
            if i >= 1:
                cell.set_property("xalign", 1.0)
            col = Gtk.TreeViewColumn(title, cell, text=i)
            col.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
            col.set_fixed_width(width)
            col.set_expand(i == 0)
            col.set_resizable(True)
            app_tree.append_column(col)
            if i == 1:
                col.get_button().set_tooltip_text("已观测的代理上传与下载流量之和（不含直连流量）。")
            elif i == 5:
                col.get_button().set_tooltip_text("按首次观测计数，极短连接可能归入「未识别」或漏计。")
        app_scroll = Gtk.ScrolledWindow()
        app_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        app_scroll.set_shadow_type(Gtk.ShadowType.IN)
        app_scroll.add(app_tree)
        self.table_stack.add_named(app_scroll, "apps")
        self.table_stack.set_visible_child_name("sources")
        self.page.pack_start(self.table_stack, True, True, 0)

        self.note = text("", "route-kicker")
        self.page.pack_start(self.note, False, False, 0)
        self.busy = self.closed = False
        self.loaded = None
        self.next_read = 0
        self.rows = []
        self.app_rows = []
        self.page.connect("destroy", self.destroyed)
        for combo in (self.days, self.service, self.app_service):
            combo.connect("changed", lambda *_: self.refresh())
        for combo in (self.order, self.app_order):
            combo.connect("changed", lambda *_: self.render())

    @staticmethod
    def choice(bar, name, options, selected):
        combo = Gtk.ComboBoxText()
        for ident, title in options:
            combo.append(ident or "all", title)
        combo.set_active_id(selected or "all")
        combo.get_accessible().set_name(name)
        bar.pack_start(combo, False, False, 0)
        return combo

    @staticmethod
    def summary(box, title):
        panel = card()
        heading = text(title, "route-kicker")
        panel.pack_start(heading, False, False, 0)
        label = text("等待记录", "route-title")
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_single_line_mode(True)
        panel.pack_start(label, False, False, 0)
        box.pack_start(panel, True, True, 0)
        return heading, label

    def mode_changed(self, button, key):
        if not button.get_active() or self.mode == key:
            return
        self.mode = key
        is_apps = key == "apps"
        self.service.set_visible(not is_apps)
        self.order.set_visible(not is_apps)
        self.app_service.set_visible(is_apps)
        self.app_order.set_visible(is_apps)
        self.table_stack.set_visible_child_name(key)
        self.loaded = None
        self.refresh()

    def destroyed(self, *_):
        self.closed = True

    def filters(self):
        combo = self.app_service if self.mode == "apps" else self.service
        scope = combo.get_active_id()
        return self.mode, int(self.days.get_active_id()), "" if scope == "all" else scope

    def refresh(self):
        key = self.filters()
        if self.closed or self.busy or (key == self.loaded and time.monotonic() < self.next_read):
            return
        self.busy = True
        mode, days, scope = key
        def read():
            try:
                sources = subscription.enabled()
                if not sources:
                    rows, began, notice = [], None, "请先在「订阅管理」添加订阅。"
                elif mode == "apps":
                    rows, began = stats.app_report(days, scope, time.time())
                    notice = ""
                else:
                    rows, began = stats.report(days, scope, time.time())
                    notice = ""
            except (OSError, sqlite3.Error, ValueError):
                rows, began, notice = [], None, "暂时无法读取统计，将自动重试。"
            GLib.idle_add(self.show_result, key, rows, began, notice)
        threading.Thread(target=read, name="subscription-stats-view", daemon=True).start()

    def show_result(self, key, rows, began, notice):
        self.busy = False
        if self.closed:
            return False
        if key != self.filters():
            self.refresh()
            return False
        self.loaded, self.next_read = key, time.monotonic() + 5
        mode = key[0]
        if mode == "apps":
            self.app_rows = rows
        else:
            self.rows = rows
        if not notice:
            if began:
                stamp = datetime.fromtimestamp(began).strftime("%m-%d %H:%M")
                prefix = "应用流量统计始于" if mode == "apps" else "用量统计始于"
                notice = f"{prefix} {stamp}"
            else:
                notice = "等待本地代理开始记录用量。"
        self.note.set_text(notice)
        self.render()
        return False

    def render(self):
        if self.mode == "apps":
            self._render_apps()
            return
        self.card1_title.set_text("检测成功率领先")
        self.card2_title.set_text("连接数最多")
        stable = []
        for r in self.rows:
            if r["eligible"]:
                stable.append(dict(r, percent=round(100*r["rate"], 1)))
        names = leaders(stable, "percent") if len(stable) >= 2 else []
        headline = "、".join(names) if names else "等待可比较的样本"
        if len(names) > 1:
            headline += "（并列）"
        self.stable.set_text(headline)
        self.stable.set_tooltip_text(headline)
        names = leaders([r for r in self.rows if r["connections"]], "connections")
        usage = "、".join(names) + ("（并列）" if len(names)>1 else "") if names else "本期暂无新连接"
        self.used.set_text(usage)
        self.used.set_tooltip_text(usage)
        order = self.order.get_active_id()
        def sort_key(r):
            if order == "rate":
                return (not r["eligible"], -(r["rate"] if r["rate"] is not None else -1), -r["rounds"], r["label"])
            return (-r[order], r["label"])
        values = []
        for r in sorted(self.rows, key=sort_key):
            rate = "待检测" if r["rate"] is None else f"{r['rate']:.1%}" + ("" if r["eligible"] else " *")
            values.append((r["label"], rate, str(r["rounds"]), str(r["nodes"]), str(r["days"]),
                           str(r["connections"]), format_bytes(r["bytes"])))
        if list(map(tuple, self.store)) != values:
            self.store.clear()
            for row in values:
                self.store.append(row)

    def _render_apps(self):
        self.card1_title.set_text("流量最高应用")
        self.card2_title.set_text("本期代理总流量")
        rows = list(self.app_rows)
        total_bytes = sum(r["bytes"] for r in rows)
        total_down = sum(r["download"] for r in rows)
        total_up = sum(r["upload"] for r in rows)
        by_bytes = sorted((r for r in rows if r["bytes"] > 0), key=lambda r: (-r["bytes"], r["app"]))
        if by_bytes:
            top = by_bytes[0]
            top_text = f"{top['app']} · {format_bytes(top['bytes'])} ({top['share']:.1%})"
        else:
            top_text = "本期暂无流量记录"
        self.stable.set_text(top_text)
        self.stable.set_tooltip_text(top_text)
        total_text = (f"{format_bytes(total_bytes)} · ↓ {format_bytes(total_down)} ↑ {format_bytes(total_up)}"
                      if total_bytes > 0 else "0 B")
        self.used.set_text(total_text)
        self.used.set_tooltip_text(total_text)
        order = self.app_order.get_active_id() or "bytes"
        values = []
        for r in sorted(rows, key=lambda item: (-item[order], -item["bytes"], item["app"])):
            share = f"{r['share']:.1%}" if total_bytes > 0 else "0.0%"
            values.append((r["app"], format_bytes(r["bytes"]), share,
                           format_bytes(r["download"]), format_bytes(r["upload"]),
                           str(r["connections"])))
        if list(map(tuple, self.app_store)) != values:
            self.app_store.clear()
            for row in values:
                self.app_store.append(row)
