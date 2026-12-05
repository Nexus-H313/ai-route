"""Local connection history for the desktop window."""
from datetime import datetime
import time

from gi.repository import GLib, Gtk, Pango
import connection_history as history
from management_view import text
import route_tool


class ConnectionsView:
    def __init__(self):
        self.page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, border_width=18)
        self.page.pack_start(text("最近连接", "route-page-title"), False, False, 0)
        self.search = Gtk.SearchEntry()
        self.search.set_placeholder_text("搜索应用、域名或线路")
        self.search.get_accessible().set_name("搜索最近连接")
        self.page.pack_start(self.search, False, False, 0)
        self.status = text("", "route-kicker")
        self.page.pack_start(self.status, False, False, 0)
        self.store = Gtk.ListStore(str, str, str, str, str, str, str)
        self.filtered = self.store.filter_new()
        self.query = ""
        self.filtered.set_visible_func(self.matches)
        self.search.connect("changed", self.search_changed)
        self.tree = Gtk.TreeView(model=self.filtered)
        self.tree.set_enable_search(False)
        self.tree.set_tooltip_column(6)
        for index, title, width in ((0, "最近活动", 100), (1, "应用", 125), (4, "实际线路", 160),
                                    (2, "目标域名 / IP", 175), (3, "策略组", 105), (5, "连接状态", 80)):
            cell = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END, xpad=6, ypad=5)
            column = Gtk.TreeViewColumn(title, cell, text=index)
            column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
            column.set_fixed_width(width)
            column.set_resizable(True)
            column.set_expand(index in (2, 4))
            self.tree.append_column(column)
            if index == 1:
                column.get_button().set_tooltip_text("“推断”表示根据旧端口转发匹配到的应用。")
        scroll = Gtk.ScrolledWindow()
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(self.tree)
        self.page.pack_start(scroll, True, True, 0)
        self.status.set_tooltip_text(f"每秒采样，短连接可能略过。最多保留 {history.MAX_ROWS} 条记录。")
        self.displayed = {}
        self.iters = {}

    def matches(self, model, it, _data=None):
        return not self.query or any(self.query in model.get_value(it, i).casefold() for i in (1, 2, 3, 4))

    def search_changed(self, entry):
        self.query = entry.get_text().strip().casefold()
        self.filtered.refilter()

    def refresh(self):
        now = int(time.time())
        try:
            saved = route_tool.read_json(history.FILE)
        except (ValueError, OSError):
            saved = {}
        live = saved.get("online") and now - saved.get("checked", 0) <= 18
        rows = history.recent(saved.get("rows", []), now)
        self.status.set_text(("正在记录" if live else "等待本地代理连接记录") +
                             f" · 近 24 小时 {len(rows)} 条")
        data = []
        today = datetime.fromtimestamp(now).date()
        for row in rows:
            last = datetime.fromtimestamp(row["last"])
            when = last.strftime("%H:%M:%S" if last.date() == today else "%m-%d %H:%M")
            app = row["app"] + ("（推断）" if row["basis"] == "inferred" else "")
            if row["app"] == history.RELAY[0]:
                app = "旧端口 · 应用未识别"
            state = ("连接中" if live else "上次可见") if row["active"] else "已结束"
            tip = f"{app}  ·  {row['host']}\n{row['group']}  ·  {row['route']}"
            # Gtk.TreeView tooltip columns use Pango markup.
            data.append(((row["id"], row["start"]),
                         (when, app, row["host"], row["group"], row["route"], state, GLib.markup_escape_text(tip))))
        # Update existing rows in place so a refresh preserves search, scroll and selection.
        values_by_key = dict(data)
        for key in self.displayed.keys() - values_by_key.keys():
            self.store.remove(self.iters.pop(key))
        for position, (key, values) in enumerate(data):
            it = self.iters.get(key)
            if it is None:
                self.iters[key] = self.store.insert(position, values)
                continue
            if self.displayed[key] != values:
                self.store[it] = values
            if self.store.get_path(it).get_indices()[0] != position:
                self.store.move_before(it, self.store.iter_nth_child(None, position))
        self.displayed = values_by_key
