"""Workspace pages for the PySide6 Ferry desktop application."""
from datetime import date
import time

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import connection_history
import platform_ops
from qt_widgets import (
    SERVICE_NAMES,
    TrendPlot,
    brand_icon,
    clock,
    duration,
    error_text,
    format_bytes,
    make_card,
    make_label,
)
import ranking
import route_tool
import storage
import subscription
import subscription_stats
from targets import PRESETS, slot_values


class _NumericItem(QTableWidgetItem):
    def __init__(self, text, sort_key):
        super().__init__(text)
        self._sort_key = sort_key
        self.setFlags(self.flags() & ~Qt.ItemFlag.ItemIsEditable)

    def __lt__(self, other):
        if isinstance(other, _NumericItem):
            return self._sort_key < other._sort_key
        return super().__lt__(other)


def _scroll_page(title_text):
    outer = QWidget()
    outer_layout = QVBoxLayout(outer)
    outer_layout.setContentsMargins(0, 0, 0, 0)
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    body = QWidget()
    layout = QVBoxLayout(body)
    layout.setContentsMargins(24, 20, 24, 24)
    layout.setSpacing(14)
    layout.addWidget(make_label(title_text, "pageTitle"))
    scroll.setWidget(body)
    outer_layout.addWidget(scroll)
    return outer, layout


class HomePage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 24)
        root.setSpacing(14)
        root.addWidget(make_label("首页", "pageTitle"))

        self.cards_row = QHBoxLayout()
        self.cards_row.setSpacing(12)
        self.service_cards = {}
        for key, spec in PRESETS.items():
            card, lay = make_card()
            head = QHBoxLayout()
            icon_btn = QPushButton(SERVICE_NAMES[key])
            icon_btn.setIcon(brand_icon(spec.title, 20))
            icon_btn.setFlat(True)
            icon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            icon_btn.clicked.connect(lambda _=False, k=key: owner.open_service(k))
            head.addWidget(icon_btn)
            head.addStretch()
            open_btn = QPushButton("线路")
            open_btn.clicked.connect(lambda _=False, k=key: owner.open_service(k))
            head.addWidget(open_btn)
            lay.addLayout(head)

            primary = make_label("尚无记录", "value", wrap=False)
            standby = make_label("备线：—", "muted", wrap=False)
            checked = make_label("最近检测：尚无记录", "kicker", wrap=False)
            lay.addWidget(primary)
            lay.addWidget(standby)
            lay.addWidget(checked)
            self.cards_row.addWidget(card, 1)
            self.service_cards[key] = (primary, standby, checked)
        root.addLayout(self.cards_row)

        trend_card, trend_lay = make_card()
        trend_lay.addWidget(make_label("过去 1 小时主线响应趋势", "sectionTitle"))
        plots_row = QHBoxLayout()
        plots_row.setSpacing(12)
        self.plots = {}
        self.readings = {}
        for key in PRESETS:
            col = QVBoxLayout()
            col.setSpacing(4)
            head = QHBoxLayout()
            head.addWidget(make_label(SERVICE_NAMES[key], "sectionTitle"))
            head.addStretch()
            reading = make_label("—", "kicker")
            head.addWidget(reading)
            col.addLayout(head)
            plot = TrendPlot(key)
            col.addWidget(plot)
            plots_row.addLayout(col, 1)
            self.plots[key] = plot
            self.readings[key] = reading
        trend_lay.addLayout(plots_row)
        root.addWidget(trend_card)
        root.addStretch()

    def refresh(self, theme_mode="system"):
        now = time.time()
        for key in PRESETS:
            report = storage.read_report(key)
            primary_lbl, standby_lbl, checked_lbl = self.service_cards[key]
            primary_lbl.setText(report.get("current") or "尚未检测")
            standby = report.get("standby")
            fresh_standby = standby and now - report.get("checked", 0) <= ranking.PAIR_GAP_SECONDS
            standby_lbl.setText(f"备线：{standby}" if fresh_standby else "备线：—")
            checked_lbl.setText(f"最近检测：{clock(report.get('checked'))}")
            self.plots[key].set_data(report, now, theme_mode)
            pts = self.plots[key].points
            if pts:
                last = pts[-1]["seconds"]
                self.readings[key].setText("失败" if last is None else f"{last:.2f}s")
            else:
                self.readings[key].setText("—")


class ServicePage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.preset = "gemini"
        self.pick_rows = {}
        self.pick_context = None
        self.details = {}
        self.report_key = None
        self.syncing = False

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 20)
        root.setSpacing(12)

        top = QHBoxLayout()
        self.title = make_label("Gemini", "pageTitle")
        top.addWidget(self.title)
        top.addStretch()
        self.scheduled_cb = QCheckBox("定时检测")
        self.scheduled_cb.toggled.connect(self._toggle_scheduled)
        self.auto_cb = QCheckBox("自动优选")
        self.auto_cb.toggled.connect(self._toggle_auto)
        top.addWidget(self.scheduled_cb)
        top.addWidget(self.auto_cb)
        root.addLayout(top)

        summary_card, summary_lay = make_card((14, 12, 14, 12), 6)
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(4)
        self.current_lbl = make_label("—", "value")
        self.standby_lbl = make_label("—", "muted")
        self.checked_lbl = make_label("尚无记录", "muted")
        self.reason_lbl = make_label("", "kicker")
        grid.addWidget(make_label("当前主线", "kicker"), 0, 0)
        grid.addWidget(make_label("近期备线", "kicker"), 0, 1)
        grid.addWidget(make_label("最近检测", "kicker"), 0, 2)
        grid.addWidget(self.current_lbl, 1, 0)
        grid.addWidget(self.standby_lbl, 1, 1)
        grid.addWidget(self.checked_lbl, 1, 2)
        summary_lay.addLayout(grid)
        summary_lay.addWidget(self.reason_lbl)
        root.addWidget(summary_card)

        self.notice = make_label("", "warning")
        self.notice.setVisible(False)
        root.addWidget(self.notice)

        self.progress = QProgressBar()
        self.progress.setVisible(False)
        root.addWidget(self.progress)

        bar = QHBoxLayout()
        self.count_lbl = make_label("线路排名", "sectionTitle")
        bar.addWidget(self.count_lbl)
        bar.addStretch()
        self.pick_btn = QPushButton("使用所选线路")
        self.pick_btn.setEnabled(False)
        self.pick_btn.clicked.connect(self._pick_selected)
        bar.addWidget(self.pick_btn)
        root.addLayout(bar)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["线路", "状态", "双端成功", "入口 1 P90", "入口 2 P90", "轮次"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in range(1, 6):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        root.addWidget(self.table, 1)

        self.detail_lbl = make_label("", "kicker")
        root.addWidget(self.detail_lbl)

    def set_preset(self, preset):
        if preset in PRESETS and preset != self.preset:
            self.preset = preset
            self.report_key = None
            spec = PRESETS[preset]
            self.title.setText(SERVICE_NAMES[preset])
            left, right = spec.labels
            self.table.setHorizontalHeaderLabels(["线路", "状态", "双端成功", f"{left} P90", f"{right} P90", "轮次"])
            try:
                storage.select_preset(preset, wait=False)
            except (BlockingIOError, OSError, ValueError):
                pass
            self.refresh()

    def _toggle_scheduled(self, checked):
        if not self.syncing:
            self.owner.apply_setting("scheduled", checked)

    def _toggle_auto(self, checked):
        if not self.syncing:
            self.owner.apply_setting("auto_select", checked)

    def _selected_name(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.table.item(rows[0].row(), 0)
        return item.text() if item else None

    def _selection_changed(self):
        name = self._selected_name()
        self.pick_btn.setEnabled(bool(name and name in self.pick_rows))
        self.detail_lbl.setText(f"{name}　{self.details.get(name, '')}" if name else "")

    def _pick_selected(self):
        name = self._selected_name()
        if not name or name not in self.pick_rows:
            return
        sig = self.pick_rows[name]
        ctx = self.pick_context
        gen = storage.selection()
        self.pick_btn.setEnabled(False)
        self.pick_btn.setText("正在切换…")

        def run():
            route_tool.select_node(name, gen, ctx, sig)

        def done(ok, err):
            self.pick_btn.setText("使用所选线路")
            if not ok:
                msg = str(err) if isinstance(err, route_tool.control.ControlError) else "切换未确认，请检查线路状态。"
                self.notice.setText(msg)
                self.notice.setVisible(True)
            else:
                self.notice.setVisible(False)
            self.report_key = None
            self.refresh()

        self.owner.bridge.run(run, done)

    def refresh(self):
        self.syncing = True
        try:
            self.scheduled_cb.setChecked(storage.scheduled_enabled())
            self.auto_cb.setChecked(not storage.paused())
        finally:
            self.syncing = False

        report = storage.read_report(self.preset)
        job = storage.progress()
        running = bool(job and job.get("preset", "gemini") == self.preset)

        self.current_lbl.setText(report.get("current") or "尚未检测")
        standby = report.get("standby")
        fresh = standby and time.time() - report.get("checked", 0) <= ranking.PAIR_GAP_SECONDS
        self.standby_lbl.setText(standby if fresh else "—")
        self.checked_lbl.setText(clock(report.get("checked")))
        self.reason_lbl.setText(report.get("reason") or "点击右上角「开始检测」测速优选。")

        err = storage.read_json("error.json")
        msg = err.get("message", "") if err and err.get("preset", "gemini") == self.preset else ""
        if not msg:
            msg = "\n".join(filter(None, (report.get("switch_error"), report.get("refresh_warning"))))
        self.notice.setText(msg)
        self.notice.setVisible(bool(msg))

        self.progress.setVisible(bool(job))
        if job:
            total = job.get("total", 0)
            done = job.get("done", 0)
            spec = PRESETS.get(job.get("preset", "gemini"))
            prefix = spec.title if spec else "检测中"
            if total > 0:
                self.progress.setRange(0, total)
                self.progress.setValue(min(done, total))
                self.progress.setFormat(f"{prefix}　{job.get('phase', '检测中')}　{done}/{total}")
            else:
                self.progress.setRange(0, 0)
                self.progress.setFormat(f"{prefix}　{job.get('phase', '检测中')}")

        preview = running and not report.get("table") and job.get("line_count") is not None
        progress_key = (job.get("started"), job.get("done")) if preview else None
        key = (self.preset, report.get("checked"), report.get("current"), progress_key)
        if key != self.report_key:
            self._rebuild({"table": job.get("recent", [])} if preview else report)
            self.report_key = key

    def _rebuild(self, report):
        selected = self._selected_name() or report.get("current")
        table = report.get("table", [])
        skipped = report.get("skipped", {})
        self.pick_rows = {r["name"]: r["signature"] for r in table if r.get("signature") and r["name"] != report.get("current")}
        self.pick_context = report.get("context")
        self.details.clear()
        self.count_lbl.setText(f"线路排名（{len(table)} 条" + (f" · {len(skipped)} 项跳过" if skipped else "") + "）")

        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        for row in table:
            samples = row["samples"]
            status = storage.row_status(row)
            if row["name"] == report.get("current"):
                status = "当前 · " + status
            elif row["name"] == report.get("standby"):
                status = "备线 · " + status
            if "country" in row:
                status += " · " + (row["country"] or "地区未知")
            rate = row.get("rate")
            pair = slot_values(row) or (None, None)
            desc = error_text(row["error"]) if row.get("error") else status
            if row.get("source"):
                desc = f"订阅「{row['source']}」 · " + desc
            if row.get("retrans") is not None:
                desc += f" · TCP 重传占比 {row['retrans']:.1%}"
            self.details[row["name"]] = desc

            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setItem(r, 0, _NumericItem(row["name"], row["name"]))
            self.table.setItem(r, 1, _NumericItem(status, status))
            self.table.setItem(r, 2, _NumericItem("—" if rate is None else f"{rate:.0%}", -1 if rate is None else rate))
            self.table.setItem(r, 3, _NumericItem(duration(pair[0]), float("inf") if pair[0] is None else pair[0]))
            self.table.setItem(r, 4, _NumericItem(duration(pair[1]), float("inf") if pair[1] is None else pair[1]))
            self.table.setItem(r, 5, _NumericItem(str(samples), samples))
        for name, detail in skipped.items():
            self.details[name] = str(detail)
            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setItem(r, 0, _NumericItem(name, name))
            self.table.setItem(r, 1, _NumericItem("未参与", "zzz"))
            for col in range(2, 6):
                self.table.setItem(r, col, _NumericItem("—", float("inf")))
        self.table.setSortingEnabled(True)
        if selected:
            for r in range(self.table.rowCount()):
                if self.table.item(r, 0).text() == selected:
                    self.table.selectRow(r)
                    break
        self._selection_changed()


class SourcesPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.busy = False
        self.stamp = object()

        outer, layout = _scroll_page("订阅管理")
        top_layout = QVBoxLayout(self)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(outer)

        add_card, add_lay = make_card()
        add_lay.addWidget(make_label("添加订阅", "sectionTitle"))
        row1 = QHBoxLayout()
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("可选备注（如：我的）")
        self.name_input.setMaximumWidth(200)
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("粘贴 Clash / Mihomo 订阅链接（HTTP / HTTPS）")
        row1.addWidget(self.name_input)
        row1.addWidget(self.url_input, 1)
        add_lay.addLayout(row1)

        btns = QHBoxLayout()
        self.add_url_btn = QPushButton("添加订阅")
        self.add_url_btn.setProperty("role", "primary")
        self.add_url_btn.clicked.connect(self._import_url)
        self.add_file_btn = QPushButton("导入 YAML 文件")
        self.add_file_btn.clicked.connect(self._import_file)
        self.add_qr_btn = QPushButton("识别二维码图片")
        self.add_qr_btn.clicked.connect(self._import_qr)
        self.refresh_all_btn = QPushButton("更新全部")
        self.refresh_all_btn.clicked.connect(lambda: self._run_source("refresh", None, None))
        btns.addWidget(self.add_url_btn)
        btns.addWidget(self.add_file_btn)
        btns.addWidget(self.add_qr_btn)
        btns.addStretch()
        btns.addWidget(self.refresh_all_btn)
        add_lay.addLayout(btns)

        self.feedback = make_label("", "muted")
        add_lay.addWidget(self.feedback)
        layout.addWidget(add_card)

        list_card, self.list_lay = make_card()
        self.list_lay.addWidget(make_label("已导入订阅", "sectionTitle"))
        self.list_container = QVBoxLayout()
        self.list_container.setSpacing(10)
        self.list_lay.addLayout(self.list_container)
        layout.addWidget(list_card)
        layout.addStretch()

    def _import_url(self):
        url = self.url_input.text().strip()
        name = self.name_input.text().strip() or None
        self._run_source("import", url, name)

    def _import_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 YAML 订阅文件", "", "YAML 文件 (*.yaml *.yml);;所有文件 (*)")
        if path:
            self._run_source("import-file", path, self.name_input.text().strip() or None)

    def _import_qr(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择二维码图片", "", "图片文件 (*.png *.jpg *.jpeg);;所有文件 (*)")
        if path:
            self._run_source("import-qr", path, self.name_input.text().strip() or None)

    def _remove(self, label):
        reply = QMessageBox.question(self, "移除订阅", f"确定移除订阅「{label}」？")
        if reply == QMessageBox.StandardButton.Yes:
            self._run_source("remove", None, label)

    def _run_source(self, action, url, name):
        if self.busy:
            return
        self.busy = True
        self._set_enabled(False)
        self.feedback.setText("正在处理订阅…")

        def run():
            return route_tool.change_source(action, url, name)

        def done(ok, value):
            self.busy = False
            self._set_enabled(True)
            if ok:
                self.feedback.setText(str(value))
                if action in ("import", "import-file", "import-qr"):
                    self.url_input.clear()
                    self.name_input.clear()
            else:
                self.feedback.setText(str(value) if isinstance(value, route_tool.control.ControlError) else "订阅操作未完成。")
            self.stamp = object()
            self.refresh()
            self.owner.refresh_all()

        self.owner.bridge.run(run, done)

    def _set_enabled(self, enabled):
        for btn in (self.add_url_btn, self.add_file_btn, self.add_qr_btn, self.refresh_all_btn):
            btn.setEnabled(enabled)

    def _format_usage(self, usage):
        if not usage:
            return ""
        parts = []
        if "upload" in usage and "download" in usage:
            used = usage["upload"] + usage["download"]
            if usage.get("total"):
                rem = max(0, usage["total"] - used)
                parts.append(f"已用 {format_bytes(used)} / 总额 {format_bytes(usage['total'])}（剩余 {format_bytes(rem)}）")
            else:
                parts.append(f"已用 {format_bytes(used)}")
        elif "remaining" in usage:
            parts.append(f"剩余 {format_bytes(usage['remaining'])}")
        if usage.get("expire") == 0:
            parts.append("长期有效")
        elif usage.get("expire"):
            parts.append("到期 " + date.fromtimestamp(usage["expire"]).isoformat())
        elif usage.get("expires_on"):
            parts.append("到期 " + str(usage["expires_on"]))
        return " · ".join(parts)

    def refresh(self):
        path = subscription.directory() / "source.json"
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        if stamp == self.stamp:
            return
        self.stamp = stamp
        while self.list_container.count():
            item = self.list_container.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        doc = subscription.load()
        sources = doc.get("sources", [])
        self.refresh_all_btn.setEnabled(bool(sources) and not self.busy)
        if not sources:
            self.list_container.addWidget(make_label("尚未添加订阅。导入订阅后点击右上角「启动代理」。", "muted"))
            return
        for src in sources:
            row_card, row_lay = make_card((12, 10, 12, 10), 4)
            head = QHBoxLayout()
            head.addWidget(make_label(src["label"], "sectionTitle"))
            head.addStretch()
            upd = QPushButton("更新")
            upd.clicked.connect(lambda _=False, lbl=src["label"]: self._run_source("refresh", None, lbl))
            rem = QPushButton("移除")
            rem.clicked.connect(lambda _=False, lbl=src["label"]: self._remove(lbl))
            head.addWidget(upd)
            head.addWidget(rem)
            row_lay.addLayout(head)
            kind = "本地文件" if "path" in src else "订阅链接"
            info = f"{kind} · {len(src['nodes'])} 条线路 · 更新于 {clock(src['updated'])}"
            usage = self._format_usage(src.get("usage", {}))
            if usage:
                info += "\n" + usage
            warn = subscription.refresh_warning(src)
            if warn:
                info += "\n" + warn
            row_lay.addWidget(make_label(info, "kicker"))
            self.list_container.addWidget(row_card)


class ProxyPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.syncing = False
        self.busy = False

        outer, layout = _scroll_page("本地代理")
        top_layout = QVBoxLayout(self)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(outer)

        addr_card, addr_lay = make_card()
        addr_lay.addWidget(make_label("本机代理地址与系统接管", "sectionTitle"))
        addr_row = QHBoxLayout()
        self.addr_lbl = make_label("127.0.0.1:8899", "value")
        self.copy_http = QPushButton("复制 HTTP 地址")
        self.copy_http.clicked.connect(lambda: self._copy("http://"))
        self.copy_socks = QPushButton("复制 SOCKS5 地址")
        self.copy_socks.clicked.connect(lambda: self._copy("socks5://"))
        addr_row.addWidget(self.addr_lbl)
        addr_row.addStretch()
        addr_row.addWidget(self.copy_http)
        addr_row.addWidget(self.copy_socks)
        addr_lay.addLayout(addr_row)
        self.desktop_status = make_label("等待确认状态", "muted")
        addr_lay.addWidget(self.desktop_status)

        follow_row = QHBoxLayout()
        follow_row.addWidget(make_label("非大陆普通流量跟随：", "muted"))
        self.follow_combo = QComboBox()
        for key in PRESETS:
            self.follow_combo.addItem(SERVICE_NAMES[key], key)
        self.follow_combo.currentIndexChanged.connect(self._follow_changed)
        follow_row.addWidget(self.follow_combo)
        follow_row.addStretch()
        addr_lay.addLayout(follow_row)
        self.follow_feedback = make_label("", "kicker")
        addr_lay.addWidget(self.follow_feedback)
        layout.addWidget(addr_card)

        core_card, core_lay = make_card()
        core_lay.addWidget(make_label("双内核对照复测与切换", "sectionTitle"))
        self.engine_lbl = make_label("当前内核：Mihomo", "value")
        self.recovery_lbl = make_label("", "kicker")
        core_lay.addWidget(self.engine_lbl)
        core_lay.addWidget(self.recovery_lbl)

        ctl_row = QHBoxLayout()
        self.preset_combo = QComboBox()
        for key in PRESETS:
            self.preset_combo.addItem(SERVICE_NAMES[key], key)
        self.node_combo = QComboBox()
        self.node_combo.setMinimumWidth(180)
        self.compare_btn = QPushButton("双内核复测")
        self.compare_btn.clicked.connect(lambda: self._core_action("compare"))
        self.use_btn = QPushButton("切换到 sing-box")
        self.use_btn.clicked.connect(lambda: self._core_action("use"))
        self.restore_btn = QPushButton("恢复 Mihomo")
        self.restore_btn.clicked.connect(lambda: self._core_action("restore"))
        ctl_row.addWidget(self.preset_combo)
        ctl_row.addWidget(self.node_combo, 1)
        ctl_row.addWidget(self.compare_btn)
        ctl_row.addWidget(self.use_btn)
        ctl_row.addWidget(self.restore_btn)
        core_lay.addLayout(ctl_row)

        self.core_result = make_label("", "kicker")
        core_lay.addWidget(self.core_result)
        layout.addWidget(core_card)
        layout.addStretch()

    def _copy(self, scheme):
        text = scheme + self.addr_lbl.text()
        QApplication.clipboard().setText(text)
        self.follow_feedback.setText(f"已复制 {text}")

    def _follow_changed(self):
        if self.syncing or self.busy:
            return
        preset = self.follow_combo.currentData()
        if not preset:
            return
        self.busy = True
        self.follow_feedback.setText("正在更新普通流量分流…")

        def run():
            return route_tool.desktop_operation("follow", preset)

        def done(ok, value):
            self.busy = False
            self.follow_feedback.setText(str(value) if ok else (str(value) if isinstance(value, RuntimeError) else "更新失败。"))
            self.refresh()

        self.owner.bridge.run(run, done)

    def _core_action(self, action):
        if self.busy:
            return
        preset = self.preset_combo.currentData()
        node = self.node_combo.currentData() or None
        self.busy = True
        self.core_result.setText("正在对照复测…" if action == "compare" else "正在切换内核…")
        self.refresh()

        def run():
            return route_tool.core_operation(action, preset, node)

        def done(ok, value):
            self.busy = False
            self.core_result.setText(str(value) if ok else (str(value) if isinstance(value, RuntimeError) else "内核操作未完成。"))
            self.refresh()

        self.owner.bridge.run(run, done)

    def refresh(self):
        port = subscription.proxy_port()
        self.addr_lbl.setText(f"127.0.0.1:{port}")
        enabled = subscription.enabled()
        powered = self.owner.power_state == "running"
        proxy = route_tool._desktop_proxy()
        try:
            dstate = proxy.status()
        except Exception:
            dstate = "unavailable"
        if powered and enabled:
            text = {"on": "Ferry 已接管系统代理", "off": "等待接管系统代理",
                    "external": "正在重新接管系统代理", "unavailable": "系统代理设置暂不可用"}.get(dstate, "代理运行中")
        elif not enabled:
            text = "请先在「订阅管理」添加订阅"
        else:
            text = "代理已停止"
        self.desktop_status.setText(text)

        self.syncing = True
        try:
            idx = self.follow_combo.findData(subscription.general_follow())
            if idx >= 0:
                self.follow_combo.setCurrentIndex(idx)
            doc = subscription.load()
            names = [n["name"] for n in doc.get("nodes", [])]
            existing = [self.node_combo.itemData(i) for i in range(self.node_combo.count())]
            if existing != ["", *names]:
                cur = self.node_combo.currentData()
                self.node_combo.clear()
                self.node_combo.addItem("当前主线", "")
                for n in names:
                    self.node_combo.addItem(n, n)
                pos = self.node_combo.findData(cur)
                if pos >= 0:
                    self.node_combo.setCurrentIndex(pos)
        finally:
            self.syncing = False

        engine = subscription.engine_state()["name"]
        other = "sing-box" if engine == "mihomo" else "Mihomo"
        self.engine_lbl.setText("当前内核：" + ("Mihomo" if engine == "mihomo" else engine))
        rec = storage.read_json("core-recovery.json")
        auto_txt = "后台自动切内核已启用" if enabled and route_tool.auto_core_enabled() else "后台自动切内核未启用"
        if rec.get("reason"):
            auto_txt += f" · {clock(rec.get('last'))} {rec['reason']}"
        self.recovery_lbl.setText(auto_txt)

        free = bool(powered and enabled and not self.busy)
        self.follow_combo.setEnabled(free)
        self.compare_btn.setEnabled(free)
        self.restore_btn.setEnabled(free and engine == "sing-box")
        self.use_btn.setText("切换到 " + other)
        cmp_rec = storage.read_json("core-compare.json")
        node = self.node_combo.currentData() or ""
        can_use = bool(
            free and cmp_rec.get("passed") and cmp_rec.get("active") == engine
            and cmp_rec.get("preset") == self.preset_combo.currentData()
            and (not node or cmp_rec.get("node") == node)
            and 0 <= time.time() - cmp_rec.get("checked", 0) <= 600
        )
        self.use_btn.setEnabled(can_use)


class ConnectionsPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 20)
        root.setSpacing(12)
        head = QHBoxLayout()
        head.addWidget(make_label("最近连接", "pageTitle"))
        head.addStretch()
        self.search = QLineEdit()
        self.search.setPlaceholderText("按应用、域名或线路筛选")
        self.search.setMinimumWidth(240)
        self.search.textChanged.connect(self.refresh)
        head.addWidget(self.search)
        root.addLayout(head)

        self.meta_lbl = make_label("", "kicker")
        root.addWidget(self.meta_lbl)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["应用", "目标主机", "策略组", "实际线路", "状态", "流量"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)

    def refresh(self):
        data = storage.read_json(connection_history.FILE)
        rows = data.get("rows", [])
        query = self.search.text().strip().casefold()
        if query:
            rows = [r for r in rows if query in f"{r.get('app','')} {r.get('host','')} {r.get('route','')} {r.get('group','')}".casefold()]
        self.meta_lbl.setText(f"共 {len(rows)} 条记录 · 最近采样 {clock(data.get('checked'))}")
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            app = row.get("app", "未识别")
            if row.get("basis") == "inferred":
                app += "（推断）"
            status = "活跃" if row.get("active") else clock(row.get("last"))
            traffic = format_bytes((row.get("upload") or 0) + (row.get("download") or 0))
            for col, text in enumerate((app, row.get("host", ""), row.get("group", ""), row.get("route", ""), status, traffic)):
                item = QTableWidgetItem(str(text))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(i, col, item)


class StatsPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 20)
        root.setSpacing(12)
        head = QHBoxLayout()
        head.addWidget(make_label("订阅统计", "pageTitle"))
        head.addStretch()
        self.days_combo = QComboBox()
        for days, title in ((1, "今天"), (7, "近 7 天"), (30, "近 30 天")):
            self.days_combo.addItem(title, days)
        self.days_combo.setCurrentIndex(1)
        self.days_combo.currentIndexChanged.connect(self.refresh)
        self.svc_combo = QComboBox()
        self.svc_combo.addItem("全部服务", "all")
        for key in PRESETS:
            self.svc_combo.addItem(SERVICE_NAMES[key], key)
        self.svc_combo.currentIndexChanged.connect(self.refresh)
        head.addWidget(self.days_combo)
        head.addWidget(self.svc_combo)
        root.addLayout(head)

        self.summary_lbl = make_label("", "kicker")
        root.addWidget(self.summary_lbl)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["订阅", "双端成功率", "检测轮次", "天数 / 节点", "连接数", "使用流量"])
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)

    def refresh(self):
        days = self.days_combo.currentData() or 7
        service = self.svc_combo.currentData() or "all"
        rows, began = subscription_stats.report(days, service, time.time())
        rows.sort(key=lambda r: (not r["eligible"], -(r["rate"] or -1), -r["bytes"], r["label"]))
        self.summary_lbl.setText(f"统计自 {clock(began)}" if began else "尚无统计数据，启动代理并完成检测后开始累计。")
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            rate = "—" if row["rate"] is None else f"{row['rate']:.1%}"
            if row["eligible"]:
                rate += "（可比）"
            vals = (
                row["label"],
                rate,
                str(row["rounds"]),
                f"{row['days']} 天 / {row['nodes']} 节点",
                str(row["connections"]),
                format_bytes(row["bytes"]),
            )
            for col, text in enumerate(vals):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(i, col, item)


class SettingsPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.syncing = False

        outer, layout = _scroll_page("设置")
        top_layout = QVBoxLayout(self)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(outer)

        det_card, det_lay = make_card()
        det_lay.addWidget(make_label("检测与优选", "sectionTitle"))
        self.scheduled_cb = QCheckBox("开启定时检测")
        self.scheduled_cb.toggled.connect(lambda v: self._edit("scheduled", v))
        self.fault_cb = QCheckBox("连接失败时自动复测")
        self.fault_cb.toggled.connect(lambda v: self._edit("fault_checks", v))
        self.auto_select_cb = QCheckBox("允许自动优选换线")
        self.auto_select_cb.toggled.connect(lambda v: self._edit("auto_select", v))
        self.auto_core_cb = QCheckBox("故障时自动切换备用内核")
        self.auto_core_cb.toggled.connect(lambda v: self._edit("auto_core", v))
        for cb in (self.scheduled_cb, self.fault_cb, self.auto_select_cb, self.auto_core_cb):
            det_lay.addWidget(cb)

        grid = QGridLayout()
        self.review_combo = QComboBox()
        for val, lbl in ((60, "1 分钟"), (120, "2 分钟"), (300, "5 分钟")):
            self.review_combo.addItem(lbl, val)
        self.review_combo.currentIndexChanged.connect(lambda: self._edit("review_seconds", self.review_combo.currentData()))

        self.full_combo = QComboBox()
        for val, lbl in ((1800, "30 分钟"), (3600, "1 小时"), (7200, "2 小时")):
            self.full_combo.addItem(lbl, val)
        self.full_combo.currentIndexChanged.connect(lambda: self._edit("full_seconds", self.full_combo.currentData()))

        self.manual_combo = QComboBox()
        for val, lbl in ((900, "15 分钟"), (1800, "30 分钟"), (3600, "1 小时")):
            self.manual_combo.addItem(lbl, val)
        self.manual_combo.currentIndexChanged.connect(lambda: self._edit("manual_seconds", self.manual_combo.currentData()))

        grid.addWidget(make_label("复测间隔", "muted"), 0, 0)
        grid.addWidget(self.review_combo, 0, 1)
        grid.addWidget(make_label("全量检测间隔", "muted"), 1, 0)
        grid.addWidget(self.full_combo, 1, 1)
        grid.addWidget(make_label("手动选线保护", "muted"), 2, 0)
        grid.addWidget(self.manual_combo, 2, 1)
        det_lay.addLayout(grid)
        layout.addWidget(det_card)

        app_card, app_lay = make_card()
        app_lay.addWidget(make_label("外观与系统", "sectionTitle"))
        theme_row = QHBoxLayout()
        theme_row.addWidget(make_label("主题模式", "muted"))
        self.theme_combo = QComboBox()
        for val, lbl in (("system", "跟随系统"), ("light", "浅色"), ("dark", "深色")):
            self.theme_combo.addItem(lbl, val)
        self.theme_combo.currentIndexChanged.connect(lambda: self._edit("theme", self.theme_combo.currentData()))
        theme_row.addWidget(self.theme_combo)
        theme_row.addStretch()
        app_lay.addLayout(theme_row)

        self.autostart_cb = QCheckBox("登录 Windows 时自动启动 Ferry")
        self.autostart_cb.setVisible(platform_ops.IS_WINDOWS)
        self.autostart_cb.toggled.connect(self._toggle_autostart)
        app_lay.addWidget(self.autostart_cb)

        links = QHBoxLayout()
        rules_btn = QPushButton("查看选线规则")
        rules_btn.clicked.connect(self._show_rules)
        guide_btn = QPushButton("打开使用说明")
        guide_btn.clicked.connect(self._open_guide)
        links.addWidget(rules_btn)
        links.addWidget(guide_btn)
        links.addStretch()
        app_lay.addLayout(links)
        layout.addWidget(app_card)
        layout.addStretch()

    def _edit(self, key, value):
        if not self.syncing and value is not None:
            self.owner.apply_setting(key, value)

    def _toggle_autostart(self, enabled):
        if not self.syncing:
            try:
                platform_ops.set_autostart(enabled)
            except OSError:
                pass

    def _show_rules(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("选线规则")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)
        for title, body in (
            ("线路达标", "最近连续三轮双端成功，近期成功率至少为 80%，两个入口的 P90 耗时均不超过 5 秒，且入口没有连续高重传。"),
            ("主线与备线", "每个 AI 服务按自己的主线出口地区优先复核备线。主线连续两轮失败、连续高重传，或同地区有持续明显更快（综合评分改善至少 20% 且 0.20 秒）的达标线路时自动切换。"),
            ("故障与慢速接管", "当前线路断线、不达标或 P90 超过 2.5 秒时，也会跨地区切换到更快的可用线路。手动选线仅在表现良好时保留；需要完全锁死节点时可关闭「自动优选」。"),
        ):
            lay.addWidget(make_label(title, "sectionTitle"))
            lay.addWidget(make_label(body, "muted"))
        ok = QPushButton("关闭")
        ok.clicked.connect(dlg.accept)
        lay.addWidget(ok, alignment=Qt.AlignmentFlag.AlignRight)
        dlg.resize(520, 300)
        dlg.exec()

    def _open_guide(self):
        guide = platform_ops.resource_dir() / "使用说明.md"
        if guide.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(guide)))

    def refresh(self):
        self.syncing = True
        try:
            prefs = storage.preferences()
            self.scheduled_cb.setChecked(storage.scheduled_enabled())
            self.fault_cb.setChecked(prefs["fault_checks"])
            self.auto_select_cb.setChecked(not storage.paused())
            self.auto_core_cb.setChecked(prefs["auto_core"])
            for combo, key in ((self.review_combo, "review_seconds"),
                               (self.full_combo, "full_seconds"),
                               (self.manual_combo, "manual_seconds"),
                               (self.theme_combo, "theme")):
                idx = combo.findData(prefs[key])
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            if platform_ops.IS_WINDOWS:
                self.autostart_cb.setChecked(platform_ops.autostart_enabled())
        finally:
            self.syncing = False
