"""Clash-style settings groups for the local AI route controller."""

from gi.repository import Gtk, Pango

import linux_updater
from management_view import page, style, text
import storage
import subscription
from targets import DEFAULT_PRESET, PRESETS

_SERVICE_LABELS = {"gemini": "Gemini", "claude": "Claude", "openai": "GPT / Codex"}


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


def detail_section(title, metadata=None):
    section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    heading = Gtk.Box(spacing=12)
    heading.pack_start(text(title, "route-title"), True, True, 0)
    if metadata:
        stamp = text(metadata, "route-kicker")
        stamp.set_xalign(1)
        heading.pack_end(stamp, False, False, 0)
    section.pack_start(heading, False, False, 0)
    return section


def detail_text(value):
    item = text(value)
    item.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    item.set_max_width_chars(48)
    item.set_selectable(True)
    return item


class SettingsView:
    def __init__(self, owner):
        self.owner = owner
        self.controls = {}
        self.rendering = False
        self.preset = DEFAULT_PRESET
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
        self.toggle(detect, "Gemini 后台检测", "check_gemini",
                    "关闭后跳过 Gemini 的后台复核、定时全检、异常复测与保活检查，不影响正常代理和手动检测/切线。")
        self.toggle(detect, "Claude 后台检测", "check_claude",
                    "关闭后跳过 Claude 的后台复核、定时全检、断连复测与保活检查，不影响正常代理和手动检测/切线。")
        self.toggle(detect, "GPT / Codex 后台检测", "check_openai",
                    "关闭后跳过 GPT / Codex 的后台复核、定时全检、断连复测与保活检查，不影响正常代理和手动检测/切线。")
        self.follow_hint = style(text("", "route-kicker"), "settings-row")
        self.follow_hint.set_no_show_all(True)
        detect.pack_start(self.follow_hint, False, False, 0)
        self.toggle(detect, "连接失败时复测", "fault_checks", "独立订阅检测已开启检测的 AI 代理连接失败，并复核 Antigravity 客户端报错。Clash 兼容模式仅监听当前选中的 gemini。")
        self.choice(detect, "独立订阅复测", "review_seconds",
                                  [(60,"1 分钟"),(120,"2 分钟"),(300,"5 分钟")],
                                  "独立订阅模式的候选复测间隔；最近 30 分钟无真实连接的服务会自动降频至 20 分钟。Clash 兼容模式由 10 分钟定时器唤醒。")
        self.choice(detect, "全量检测间隔", "full_seconds",
                                [(1800,"30 分钟"),(3600,"1 小时"),(7200,"2 小时")],
                                "达到间隔后的下一次常规定时任务会全检；手动检测可随时开始。")
        switch = group(left, "主备切换")
        self.toggle(switch, "故障时自动切换内核", "auto_core", "独立代理反复连接失败时，在后台验证备用内核。检测到正在传输的连接会延后接管。")
        self.toggle(switch, "自动优选", "auto_select", "允许在实测达到换线条件后切换节点。")
        self.choice(switch, "倍率偏好", "cost_mode",
                    [("prefer_low", "优先低倍率（≤ 1x）"),
                     ("balanced", "不限制（速度优先）"),
                     ("low_only", "尽量避免高倍率（仅应急）")],
                    "自动识别节点名中的流量倍率（如 x0.1、1.5倍、x2.0，未标注按 1x 计）。优先低倍率模式在 ≤ 1x 线路健康且较快时不会为提速切向高倍率，并会从高倍率自动回切；仅在故障或慢速时用高倍率兜底。",
                    cast=str)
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

        version_box = Gtk.Box(spacing=8)
        version_box.set_valign(Gtk.Align.CENTER)
        self.version_label = text(f"v{linux_updater.current_version()}", "route-kicker")
        self.update_pill = style(Gtk.Button(label="发现新版本"), "update-pill")
        self.update_pill.set_no_show_all(True)
        self.update_pill.connect("clicked", lambda *_: owner.open_available_update())
        self.check_update_btn = style(Gtk.Button(label="检查更新"), "route-secondary")
        self.check_update_btn.connect("clicked", lambda *_: owner.check_updates(manual=True))
        version_box.pack_start(self.version_label, False, False, 0)
        version_box.pack_start(self.update_pill, False, False, 0)
        version_box.pack_start(self.check_update_btn, False, False, 0)
        setting_row(runtime, "当前版本", version_box,
                    "通过 GitHub Releases 检查更新，用户目录安装版支持 SHA-256 校验一键升级。")

        self.auto_update_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.auto_update_switch.set_active(linux_updater.auto_check_enabled())
        self.auto_update_switch.get_accessible().set_name("启动时自动检查更新")
        self.auto_update_switch.connect("notify::active", self.auto_update_changed)
        setting_row(runtime, "启动时自动检查更新", self.auto_update_switch,
                    "每 6 小时检查一次 GitHub 新版本，发现新版本时自动弹窗提醒一次。")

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

    def choice(self, box, title, key, items, tip, cast=int):
        combo = Gtk.ComboBoxText(valign=Gtk.Align.CENTER)
        for value, name in items:
            combo.append(str(value), name)
        combo.get_accessible().set_name(title)
        combo.connect("changed", lambda w: self.edit(key, cast(w.get_active_id())) if w.get_active_id() else None)
        self.controls[key] = combo
        return setting_row(box, title, combo, tip)

    def theme_changed(self, w, value):
        if w.get_active():
            self.edit("theme", value)

    def auto_update_changed(self, switch, _param):
        if not self.rendering:
            try:
                linux_updater.set_auto_check_enabled(switch.get_active())
            except OSError:
                pass

    def set_update_state(self, status_text="", *, busy=False, available=None):
        self.check_update_btn.set_sensitive(not busy)
        self.check_update_btn.set_label("检查中…" if busy else "检查更新")
        ver = f"v{linux_updater.current_version()}"
        self.version_label.set_text(f"{ver} · {status_text}" if status_text else ver)
        if available:
            self.update_pill.set_label(f"● 发现 v{available['latest']}")
            self.update_pill.show()
        else:
            self.update_pill.hide()

    def edit(self, key, value):
        if not self.rendering:
            self.owner.apply_setting(key, value)

    def set_wide(self, wide):
        self.cards.set_orientation(Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL)
        self.cards.set_homogeneous(wide)

    def sync(self, values, scheduled, automatic, source, preset, error):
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
            for key in storage.SERVICE_CHECK_KEYS.values():
                self.controls[key].set_sensitive(scheduled)
            self.controls["fault_checks"].set_sensitive(scheduled)
            self.controls["auto_core"].set_sensitive(scheduled and automatic)
            follow_hint = ""
            if scheduled and subscription.enabled():
                follow = subscription.general_follow()
                if not storage.service_check_enabled(follow, values):
                    label = _SERVICE_LABELS.get(follow, follow)
                    follow_hint = f"提示：当前普通网页流量正跟随 {label}，关闭后仍正常代理但不再自动换线。"
            self.follow_hint.set_text(follow_hint)
            self.follow_hint.set_visible(bool(follow_hint))
            # Interval preferences can be set even before an independent subscription is added.
            self.source.set_text(source)
            self.target.set_text(PRESETS[preset].title)
            want_auto_update = linux_updater.auto_check_enabled()
            if self.auto_update_switch.get_active() != want_auto_update:
                self.auto_update_switch.set_active(want_auto_update)
            self.notice.set_text(error)
            self.notice.set_visible(bool(error))
            self.preset = preset
        finally:
            self.rendering = False

    def details(self, title, sections):
        dialog = Gtk.Dialog(title=title, transient_for=self.owner, modal=True,
                            destroy_with_parent=True, use_header_bar=True)
        style(dialog, "route-shell")
        header = dialog.get_header_bar()
        header.set_show_close_button(True)
        header.set_decoration_layout(":close")
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        body = style(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, border_width=20),
                     "settings-detail-body")
        body.set_valign(Gtk.Align.START)
        for i, section in enumerate(sections):
            if i:
                body.pack_start(Gtk.Separator(), False, False, 0)
            body.pack_start(section, False, False, 0)
        scroll.add(body)
        dialog.get_content_area().pack_start(scroll, True, True, 0)

        # Wrapped labels must be measured at the opening width. Their height
        # at GTK's minimum width can be many times the height of the text.
        area = self.owner.get_display().get_monitor_at_window(self.owner.get_window()).get_workarea()
        width = max(1, min(540, self.owner.get_allocated_width() - 32, area.width - 40))
        limit = max(1, min(560, self.owner.get_allocated_height() - 92, area.height - 100))
        body.show_all()
        _, height = body.get_preferred_height_for_width(width)
        scroll.set_min_content_height(min(height, limit))
        dialog.set_default_size(width, -1)
        dialog.connect("response", lambda d, _: d.destroy())
        dialog.set_focus(scroll)
        dialog.show_all()
        return dialog

    def show_rules(self):
        rules = [
            ("线路达标", "最近连续三轮双端成功，近期成功率至少为 80%，两个入口的 P90 耗时均不超过 5 秒，且入口没有连续高重传。"),
            ("主线与备线", "每个 AI 服务按自己的主线出口地区优先复核备线。主线连续两轮失败、连续高重传，或同地区有持续明显更快（综合评分改善至少 20% 且 0.20 秒）的达标线路时自动切换。"),
            ("流量倍率偏好", "自动从节点名解析流量倍率（如 x0.1、1.5倍、x2.0，未标注按 1x 计）。默认「优先低倍率」在 ≤ 1x 线路健康且 P90 ≤ 2.5 秒时不会为提速切向高倍率，且会从高倍率自动回切到低倍率，但保留高倍率作为断线或慢速兜底。"),
            ("故障与慢速接管", "当前线路断线、不达标或 P90 超过 2.5 秒时，也会跨地区切换到更快的可用线路。手动选线仅在表现良好时保留；需要完全锁死节点时可关闭「自动优选」。"),
        ]
        sections = []
        for heading, rule in rules:
            section = detail_section(heading)
            section.pack_start(detail_text(rule), False, False, 0)
            sections.append(section)
        return self.details("选线规则", sections)

    def show_decision(self):
        from route_tool import change_time, read_json, scoped_file

        try:
            reports = {key: read_json(scoped_file("report", key)) for key in PRESETS}
        except (OSError, ValueError):
            return self.details("最近检测与换线", [detail_text("暂时无法读取检测记录，请稍后再试。")])

        report = reports[self.preset]
        summary = detail_section(f"{PRESETS[self.preset].title} · 最近检测", change_time(report.get("checked")))
        summary.pack_start(detail_text(report.get("reason") or "尚无检测记录"), False, False, 0)
        sections = [summary]
        changes = [(PRESETS[key].title, report["last_change"]) for key, report in reports.items()
                   if report.get("last_change")]
        for title, change in sorted(changes, key=lambda entry: entry[1].get("ts") or 0, reverse=True):
            stamp = change_time(change.get("ts"))
            if change.get("by"):
                stamp += " · " + change["by"]
            section = detail_section(f"{title} · 最近换线", stamp)
            fields = [("原线路", change.get("old") or "—"), ("新线路", change.get("new") or "—")]
            reason, _, region = (change.get("reason") or "").partition(" · 出口地区 ")
            if reason:
                fields.append(("原因", reason))
            if region:
                fields.append(("出口地区", region))
            grid = Gtk.Grid(column_spacing=14, row_spacing=5)
            for row, (caption, value) in enumerate(fields):
                key = text(caption, "route-kicker")
                key.set_valign(Gtk.Align.START)
                key.set_margin_top(2)
                item = detail_text(value)
                item.set_hexpand(True)
                key.set_mnemonic_widget(item)
                grid.attach(key, 0, row, 1, 1)
                grid.attach(item, 1, row, 1, 1)
            section.pack_start(grid, False, False, 0)
            sections.append(section)
        if not changes:
            sections.append(text("尚无换线记录", "route-muted"))
        return self.details("最近检测与换线", sections)
