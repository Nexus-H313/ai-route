"""Clash-style settings groups for the local AI route controller."""

from gi.repository import Gtk, Pango

from management_view import page, style, text
from targets import PRESETS


def group(column, title):
    box = style(Gtk.Box(orientation=Gtk.Orientation.VERTICAL), "settings-group")
    box.pack_start(style(text(title), "settings-heading"), False, False, 0)
    column.pack_start(box, False, False, 0)
    return box


def setting_row(box, title, widget, tip=None, activated=None):
    row = Gtk.Box(spacing=8)
    name = text(title)
    name.set_valign(Gtk.Align.CENTER)
    row.pack_start(name, True, True, 0)
    row.pack_end(widget, False, False, 0)
    if activated:
        wrapper = style(Gtk.Button(), "settings-link")
        wrapper.connect("clicked", lambda *_: activated())
        wrapper.get_accessible().set_name(title)
        wrapper.add(row)
    else:
        wrapper = row
    style(wrapper, "settings-row")
    if tip:
        wrapper.set_tooltip_text(tip)
    box.pack_start(wrapper, False, False, 0)
    return wrapper


def link(box, title, activated):
    arrow = Gtk.Image.new_from_icon_name("go-next-symbolic", Gtk.IconSize.MENU)
    return setting_row(box, title, arrow, activated=activated)


class SettingsView:
    def __init__(self, owner):
        self.owner = owner
        self.controls = {}
        self.rendering = False
        self.report = {}
        self.page, body = page("设置")
        self.cards = Gtk.Box(spacing=12)
        self.cards.set_valign(Gtk.Align.START)
        body.pack_start(self.cards, False, False, 0)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for col in (left, right):
            self.cards.pack_start(col, True, True, 0)

        detect = group(left, "检测设置")
        self.toggle(detect, "定时检测", "scheduled", "后台按计划检测，关闭窗口后也能运行。")
        self.toggle(detect, "连接失败时复测", "fault_checks", "独立订阅检测三个 AI 的代理连接失败，并复核 Antigravity 客户端报错。Clash 兼容模式仅监听当前选中的 gemini。")
        self.choice(detect, "独立订阅复测", "review_seconds",
                                  [(60,"1 分钟"),(120,"2 分钟"),(300,"5 分钟")],
                                  "独立订阅模式的候选复测间隔。Clash 兼容模式由 10 分钟定时器唤醒。")
        self.choice(detect, "全量检测间隔", "full_seconds",
                                [(1800,"30 分钟"),(3600,"1 小时"),(7200,"2 小时")],
                                "达到间隔后的下一次常规定时任务会全检；手动检测可随时开始。")
        switch = group(left, "主备切换")
        self.toggle(switch, "故障时自动切换内核", "auto_core", "独立代理反复连接失败时，在后台验证备用内核。检测到正在传输的连接会延后接管。")
        self.toggle(switch, "自动优选", "auto_select", "允许在实测达到换线条件后切换节点。")
        self.choice(switch, "手动选线保护", "manual_seconds",
                    [(900,"15 分钟"),(1800,"30 分钟"),(3600,"1 小时")],
                    "应用于下次手动选线或识别到外部改选时；已开始的保护期按原到期时间结束。")
        link(switch, "选线规则", self.show_rules)

        appearance = group(right, "外观")
        self.themes = {}
        segments = style(Gtk.Box(spacing=0), "settings-segments")
        first = None
        for value, title in (("light","浅色"),("dark","深色"),("system","系统")):
            tab = Gtk.RadioButton.new_with_label_from_widget(first, title)
            first = first or tab
            tab.set_mode(False)
            self.themes[value] = tab
            tab.connect("toggled", self.theme_changed, value)
            segments.pack_start(tab, False, False, 0)
        setting_row(appearance, "主题模式", segments)

        runtime = group(right, "运行信息")
        self.source = text("", "route-kicker")
        setting_row(runtime, "线路来源", self.source)
        self.target = text("", "route-kicker")
        setting_row(runtime, "当前检测目标", self.target)
        link(runtime, "最近检测与换线", self.show_decision)
        link(runtime, "打开使用说明", owner.open_guide)
        self.notice = text("", "route-warning")
        self.notice.set_no_show_all(True)
        body.pack_start(self.notice, False, False, 0)
        self.set_wide(True)

    def toggle(self, box, title, key, tip):
        switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        switch.get_accessible().set_name(title)
        switch.connect("notify::active", lambda w, _: self.edit(key, w.get_active()))
        self.controls[key] = switch
        return setting_row(box, title, switch, tip)

    def choice(self, box, title, key, items, tip):
        combo = Gtk.ComboBoxText(valign=Gtk.Align.CENTER)
        for value, name in items:
            combo.append(str(value), name)
        combo.get_accessible().set_name(title)
        combo.connect("changed", lambda w: self.edit(key, int(w.get_active_id())) if w.get_active_id() else None)
        self.controls[key] = combo
        return setting_row(box, title, combo, tip)

    def theme_changed(self, w, value):
        if w.get_active():
            self.edit("theme", value)

    def edit(self, key, value):
        if not self.rendering:
            self.owner.apply_setting(key, value)

    def set_wide(self, wide):
        self.cards.set_orientation(Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL)
        self.cards.set_homogeneous(wide)

    def sync(self, values, scheduled, automatic, source, preset, report, error):
        self.rendering = True
        try:
            self.themes[values["theme"]].set_active(True)
            state = dict(values, scheduled=scheduled, auto_select=automatic)
            for key, widget in self.controls.items():
                if isinstance(widget, Gtk.Switch):
                    if widget.get_active() != state[key]:
                        widget.set_active(state[key])
                elif widget.get_active_id() != str(state[key]):
                    widget.set_active_id(str(state[key]))
            self.controls["fault_checks"].set_sensitive(scheduled)
            self.controls["auto_core"].set_sensitive(scheduled and automatic)
            # Interval preferences can be set even before an independent subscription is added.
            self.source.set_text(source)
            self.target.set_text(PRESETS[preset].title)
            self.notice.set_text(error)
            self.notice.set_visible(bool(error))
            self.report = report
        finally:
            self.rendering = False

    def details(self, title, lines):
        dialog = Gtk.Dialog(title=title, transient_for=self.owner, modal=True, destroy_with_parent=True)
        dialog.set_default_size(410, -1)
        dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
        box = dialog.get_content_area()
        box.set_border_width(16)
        box.set_spacing(12)
        for key, value in lines:
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            col.pack_start(text(key,"route-kicker"), False, False, 0)
            item = text(value)
            item.set_max_width_chars(44)
            item.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            item.set_selectable(True)
            col.pack_start(item, False, False, 0)
            box.pack_start(col, False, False, 0)
        dialog.connect("response", lambda d,_: d.destroy())
        dialog.show_all()

    def show_rules(self):
        self.details("选线规则", [
            ("线路达标","最近连续三轮双端成功，近期成功率至少为 80%，两个入口的 P90 耗时均不超过 5 秒，且入口没有连续高重传。"),
            ("主线与备线","每个 AI 服务按自己的主线出口地区优先复核备线。主线连续两轮检测失败时，优先切到同地区已达标的线路。"),
            ("故障接管","同地区没有达标备线时，再考虑其他可用线路。手动保护期内保留所选线路。")
        ])

    def show_decision(self):
        from route_tool import change_time
        report = self.report
        change = report.get("last_change") or {}
        lines = [("最近检测", change_time(report.get("checked"))),
                 ("当轮决定", report.get("reason") or "尚无检测记录")]
        if change:
            lines.extend([("最近换线", f"{change_time(change.get('ts'))}　{change.get('by','')}"),
                          ("线路", f"{change.get('old','—')} → {change.get('new','—')}")])
            if change.get("reason"):
                lines.append(("换线原因",change["reason"]))
        else:
            lines.append(("最近换线","尚无换线记录"))
        self.details("最近检测与换线",lines)
