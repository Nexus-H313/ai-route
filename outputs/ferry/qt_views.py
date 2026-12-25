"""Workspace pages for the PySide6 Ferry desktop application, faithful to Linux GTK design."""
from datetime import date, datetime
import html
import math
import re
import threading
import time

from PySide6.QtCore import QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

import connection_history
import platform_ops
import qt_theme
from qt_widgets import (
    ElidedLabel,
    FerryComboBox,
    SERVICE_NAMES,
    SegmentedControl,
    ToggleSwitch,
    TrendTile,
    app_pixmap,
    brand_pixmap,
    clock,
    duration,
    error_text,
    format_bytes,
    glyph_pixmap,
    make_card,
    make_divider,
    make_label,
    set_prop,
    trend_samples,
)
import ranking
import route_tool
import storage
import subscription
import subscription_stats
from targets import PRESETS, slot_values
import win_updater


class _NumericItem(QTableWidgetItem):
    def __init__(self, text, sort_key, align=Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter):
        super().__init__(text)
        self._sort_key = sort_key
        self.setTextAlignment(align)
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
    body.setObjectName("FerryPageBody")
    layout = QVBoxLayout(body)
    layout.setContentsMargins(20, 18, 20, 22)
    layout.setSpacing(14)
    if title_text is not None:
        layout.addWidget(make_label(title_text, "pageTitle"))
    scroll.setWidget(body)
    outer_layout.addWidget(scroll)
    return outer, layout


def _quota_summary(usage):
    if not usage:
        return "流量额度未提供", "有效期未提供", None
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
            expiry = "到期日 " + str(day)
        elif isinstance(reset_day, int) and 1 <= reset_day <= 31:
            expiry = f"每月 {reset_day} 日重置流量"
        else:
            expiry = "有效期未提供"
    return " · ".join(parts), expiry, fraction


_SOURCE_CACHE = {"stamp": object(), "doc": {}}


def _cached_source_doc():
    path = subscription.directory() / "source.json"
    minute = int(time.time() // 60)
    try:
        st = path.stat()
        stamp = (str(path), st.st_ino, st.st_mtime_ns, st.st_size, minute)
    except FileNotFoundError:
        stamp = (str(path), None)
    if stamp != _SOURCE_CACHE["stamp"]:
        _SOURCE_CACHE["stamp"] = stamp
        _SOURCE_CACHE["doc"] = subscription.load()
    return _SOURCE_CACHE["doc"]


def _leaders(rows, key):
    if not rows:
        return []
    best = max(row[key] for row in rows)
    return [row["label"] for row in rows if row[key] == best]


class HomePage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        outer, layout = _scroll_page("首页")
        top_layout = QVBoxLayout(self)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(outer)

        # Row 1: 3 AI service cards matching Linux HomeView
        self.cards_row = QHBoxLayout()
        self.cards_row.setSpacing(12)
        self.service_cards = {}
        for key, spec in PRESETS.items():
            card, lay = make_card((16, 15, 16, 15), 11, role="panelPad")
            head = QHBoxLayout()
            head.setSpacing(9)
            logo = QLabel()
            logo.setPixmap(brand_pixmap(spec.title, 29))
            logo.setFixedSize(29, 29)
            head.addWidget(logo)
            head.addWidget(make_label(spec.title, "sectionTitle", wrap=False))
            head.addStretch()
            open_btn = QPushButton("线路")
            open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            open_btn.clicked.connect(lambda _=False, k=key: owner.open_service(k))
            head.addWidget(open_btn)
            lay.addLayout(head)

            sec1 = QVBoxLayout()
            sec1.setSpacing(3)
            sec1.addWidget(make_label("上次确认的主线", "kicker", wrap=False))
            primary = ElidedLabel("等待检测", "homePrimary")
            sec1.addWidget(primary)
            lay.addLayout(sec1)

            sec2 = QVBoxLayout()
            sec2.setSpacing(3)
            sec2.addWidget(make_label("最近复核的备线", "kicker", wrap=False))
            standby = ElidedLabel("待复核", "muted")
            sec2.addWidget(standby)
            lay.addLayout(sec2)

            checked = make_label("上次检测　—", "kicker", wrap=False)
            lay.addWidget(checked)
            self.cards_row.addWidget(card, 1)
            self.service_cards[key] = (primary, standby, checked)
        layout.addLayout(self.cards_row)

        # Row 2: 2 tool cards (订阅来源 & 后台优选) matching Linux HomeView
        tools_row = QHBoxLayout()
        tools_row.setSpacing(12)
        self.source_lbl = make_label("尚未添加订阅", "muted")
        self.automation_lbl = make_label("已停止", "muted")
        for title, value_lbl, btn_text, target in (
            ("订阅来源", self.source_lbl, "管理", "sources"),
            ("后台优选", self.automation_lbl, "设置", "settings"),
        ):
            card, lay = make_card((16, 15, 16, 15), 12, role="panelPad")
            head = QHBoxLayout()
            head.setSpacing(8)
            head.addWidget(make_label(title, "sectionTitle", wrap=False))
            head.addStretch()
            btn = QPushButton(btn_text)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, t=target: owner.navigate(t))
            head.addWidget(btn)
            lay.addLayout(head)
            lay.addWidget(value_lbl)
            tools_row.addWidget(card, 1)
        layout.addLayout(tools_row)

        # Row 3: Tinted response trend card matching Linux HomeView
        trend_card, trend_lay = make_card((16, 15, 16, 15), 12, role="panelPad")
        trend_head = QHBoxLayout()
        trend_head.addWidget(make_label("主线响应趋势", "sectionTitle", wrap=False))
        trend_head.addStretch()
        self.trend_status = make_label("近 1 小时", "kicker", wrap=False)
        trend_head.addWidget(self.trend_status)
        trend_lay.addLayout(trend_head)

        tiles_row = QHBoxLayout()
        tiles_row.setSpacing(10)
        self.tiles = {}
        self.plots = {}
        for key, spec in PRESETS.items():
            tile = TrendTile(key, spec.title)
            tiles_row.addWidget(tile, 1)
            self.tiles[key] = tile
            self.plots[key] = tile.plot
        trend_lay.addLayout(tiles_row)

        self.trend_scale = make_label("暂无复核记录", "kicker", wrap=False)
        trend_lay.addWidget(self.trend_scale)
        layout.addWidget(trend_card)
        layout.addStretch()

    def refresh(self, theme_mode="system"):
        now = time.time()
        reports = {key: storage.read_report(key) for key in PRESETS}
        series = {key: trend_samples(reports[key], now) for key in PRESETS}
        values = [p["seconds"] for pts in series.values() for p in pts]
        upper = max(1, math.ceil(max((v for v in values if v is not None), default=1)))

        for key in PRESETS:
            report = reports[key]
            primary_lbl, standby_lbl, checked_lbl = self.service_cards[key]
            cur = report.get("current") or "等待检测"
            primary_lbl.setText(cur)
            primary_lbl.setToolTip(report.get("current") or "")
            checked = report.get("checked", 0)
            standby = report.get("standby")
            fresh_standby = standby if (standby and now - checked <= ranking.PAIR_GAP_SECONDS) else None
            standby_lbl.setText(fresh_standby or "待复核")
            standby_lbl.setToolTip(fresh_standby or "")
            when = time.strftime("%m-%d %H:%M", time.localtime(checked)) if checked else "—"
            checked_lbl.setText("上次检测　" + when)
            self.tiles[key].update_tile(series[key], now, upper, theme_mode)

        count = len(values)
        failures = values.count(None)
        self.trend_status.setText(f"近 1 小时  ·  {count} 次复核" if count else "近 1 小时")
        if count:
            notes = []
            if count > failures:
                notes.append(f"0–{upper} 秒")
            if failures:
                notes.append(f"◇  {failures} 次探测失败")
            scale = "     ".join(notes)
            self.trend_scale.setToolTip("三项服务使用相同的响应时间刻度。")
        else:
            scale = "暂无复核记录"
            self.trend_scale.setToolTip("")
        self.trend_scale.setText(scale)

        doc = _cached_source_doc()
        sources = doc.get("sources", [])
        if subscription.enabled():
            self.source_lbl.setText(f"{len(sources)} 份订阅")
        elif route_tool.control.verge_configured():
            self.source_lbl.setText("Clash 兼容模式")
        else:
            self.source_lbl.setText("尚未添加订阅")

        if subscription.stopped():
            self.automation_lbl.setText("已停止")
        else:
            scheduled = storage.scheduled_enabled()
            automatic = not storage.paused()
            status = "定时检测已开启" if scheduled else "手动检测"
            status += " · " + ("允许自动换线" if automatic else "仅检测")
            job = storage.progress()
            if job and job.get("preset") in PRESETS:
                status += "\n正在检测 " + PRESETS[job["preset"]].title
            self.automation_lbl.setText(status)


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
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        # Page header bar: large lowercase title + optional Claude env button + status chip
        top = QHBoxLayout()
        top.setSpacing(10)
        self.title = make_label("gemini", "pageTitle", wrap=False)
        top.addWidget(self.title)
        top.addStretch()
        self.env_btn = QPushButton("环境检测")
        self.env_btn.setToolTip("查看 Claude 线路出口、桌面网络和本机浏览器的检测结果")
        self.env_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.env_btn.clicked.connect(lambda: owner.open_claude_detail(None))
        self.env_btn.setVisible(False)
        top.addWidget(self.env_btn)
        self.mode_chip = make_label("等待检测", "chip", wrap=False)
        self.mode_chip.setToolTip("上次检测时主线的评估结果")
        top.addWidget(self.mode_chip)
        root.addLayout(top)

        # Dual equal-width summary cards matching Linux ranking.png
        summary_row = QHBoxLayout()
        summary_row.setSpacing(12)

        primary_card, primary_lay = make_card((16, 14, 16, 14), 8, role="panelPad")
        p_head = QHBoxLayout()
        p_head.setSpacing(7)
        self.primary_glyph = QLabel()
        self.primary_glyph.setFixedSize(16, 16)
        p_head.addWidget(self.primary_glyph)
        self.node_caption = make_label("当前主线 · 上次确认", "kicker", wrap=False)
        p_head.addWidget(self.node_caption)
        p_head.addStretch()
        primary_lay.addLayout(p_head)
        self.current_lbl = ElidedLabel("尚无检测记录", "heroTitle")
        primary_lay.addWidget(self.current_lbl)
        summary_row.addWidget(primary_card, 1)

        backup_card, backup_lay = make_card((16, 14, 16, 14), 8, role="panelPad")
        b_head = QHBoxLayout()
        b_head.setSpacing(7)
        self.backup_glyph = QLabel()
        self.backup_glyph.setFixedSize(16, 16)
        b_head.addWidget(self.backup_glyph)
        b_head.addWidget(make_label("备用线路", "kicker", wrap=False))
        b_head.addStretch()
        backup_lay.addLayout(b_head)
        self.standby_lbl = ElidedLabel("待确认", "standbyTitle")
        backup_lay.addWidget(self.standby_lbl)
        summary_row.addWidget(backup_card, 1)
        root.addLayout(summary_row)

        # Controls bar with ToggleSwitches matching Linux ranking.png
        controls = QFrame()
        controls.setProperty("role", "controlsBar")
        c_lay = QHBoxLayout(controls)
        c_lay.setContentsMargins(14, 9, 14, 9)
        c_lay.setSpacing(10)
        c_lay.addWidget(make_label("定时检测", wrap=False))
        self.scheduled_sw = ToggleSwitch()
        self.scheduled_sw.setToolTip("定时复核当前与候选，发现 Antigravity 网络错误时提前复测。")
        self.scheduled_sw.toggled.connect(self._toggle_scheduled)
        c_lay.addWidget(self.scheduled_sw)
        c_lay.addSpacing(10)
        c_lay.addWidget(make_label("自动优选", wrap=False))
        self.auto_sw = ToggleSwitch()
        self.auto_sw.setToolTip("允许检测完成后将新连接切换至优选线路。")
        self.auto_sw.toggled.connect(self._toggle_auto)
        c_lay.addWidget(self.auto_sw)
        c_lay.addStretch()
        self.checked_lbl = make_label("最近检测　—", "kicker", wrap=False)
        c_lay.addWidget(self.checked_lbl)
        root.addWidget(controls)

        self.notice = make_label("", "warning")
        self.notice.setVisible(False)
        root.addWidget(self.notice)

        self.progress_box = QWidget()
        pb_lay = QVBoxLayout(self.progress_box)
        pb_lay.setContentsMargins(2, 0, 2, 0)
        pb_lay.setSpacing(5)
        self.progress_lbl = make_label("", "navName", wrap=False)
        self.progress_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        pb_lay.addWidget(self.progress_lbl)
        pb_lay.addWidget(self.progress)
        self.progress_box.setVisible(False)
        root.addWidget(self.progress_box)

        # Integrated Ranking card (header + borderless table + footer note)
        ranking_card, ranking_lay = make_card((0, 0, 0, 0), 0, role="card")
        section_head = QFrame()
        section_head.setProperty("role", "sectionHead")
        sh_lay = QHBoxLayout(section_head)
        sh_lay.setContentsMargins(16, 11, 16, 11)
        sh_lay.setSpacing(10)
        self.ranking_title = make_label("线路排名", "sectionTitle", wrap=False)
        sh_lay.addWidget(self.ranking_title)
        self.pass_count_lbl = make_label("等待全检", "kicker", wrap=False)
        sh_lay.addWidget(self.pass_count_lbl)
        sh_lay.addStretch()
        self.count_lbl = make_label("", "kicker", wrap=False)
        sh_lay.addWidget(self.count_lbl)
        self.pick_btn = QPushButton("使用所选线路")
        self.pick_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pick_btn.setToolTip("手动选用订阅节点，新连接将走该线路。自动优选会在设置的保护期内保留此选择。")
        self.pick_btn.setEnabled(False)
        self.pick_btn.setVisible(False)
        self.pick_btn.clicked.connect(self._pick_selected)
        sh_lay.addWidget(self.pick_btn)
        ranking_lay.addWidget(section_head)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["线路", "上次评估", "双端成功率", "Gemini P90", "Antigravity P90", "轮数"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.table.setSortingEnabled(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        hdr = self.table.horizontalHeader()
        hdr.setHighlightSections(False)
        hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in ((1, 180), (2, 82), (3, 94), (4, 94), (5, 58)):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(col, width)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.table.cellDoubleClicked.connect(self._row_double_clicked)
        ranking_lay.addWidget(self.table, 1)

        self.detail_lbl = make_label("", "noteBar", wrap=True)
        self.detail_lbl.setVisible(False)
        ranking_lay.addWidget(self.detail_lbl)
        root.addWidget(ranking_card, 1)

    def apply_theme(self, mode):
        pal = qt_theme.palette(mode)
        self.primary_glyph.setPixmap(glyph_pixmap("primary_route", pal["muted"], 15))
        self.backup_glyph.setPixmap(glyph_pixmap("backup_route", pal["muted"], 15))
        self.scheduled_sw.set_theme_mode(mode)
        self.auto_sw.set_theme_mode(mode)

    def set_preset(self, preset):
        if preset in PRESETS:
            changed = preset != self.preset
            self.preset = preset
            if changed:
                self.report_key = None
            spec = PRESETS[preset]
            self.title.setText(spec.title)
            self.env_btn.setVisible(preset == "claude")
            left, right = spec.labels
            self.table.setHorizontalHeaderLabels(["线路", "上次评估", "双端成功率", f"{left} P90", f"{right} P90", "轮数"])
            try:
                storage.select_preset(preset, wait=False)
            except (BlockingIOError, OSError, ValueError):
                pass
            if changed:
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

    def _row_double_clicked(self, row, _col):
        if self.preset == "claude":
            item = self.table.item(row, 0)
            if item:
                self.owner.open_claude_detail(item.text())

    def _selection_changed(self):
        name = self._selected_name()
        self.pick_btn.setEnabled(bool(name and name in self.pick_rows))
        if name:
            self.detail_lbl.setText(f"{name}　{self.details.get(name, '')}")
            self.detail_lbl.setVisible(True)
        else:
            self.detail_lbl.setText("")
            self.detail_lbl.setVisible(False)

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
            self.scheduled_sw.setChecked(storage.scheduled_enabled())
            self.auto_sw.setChecked(not storage.paused())
        finally:
            self.syncing = False

        report = storage.read_report(self.preset)
        job = storage.progress()
        job_preset = job.get("preset", "gemini") if job else None
        other_job = bool(job) and job_preset != self.preset
        running = bool(job) and not other_job

        current_row = next((r for r in report.get("table", []) if r["name"] == report.get("current")), None)
        mode_text = route_tool.row_status(current_row) if current_row else ("检测中" if running else "等待检测")
        self.mode_chip.setText(mode_text)
        if current_row:
            good = (current_row.get("ready") and current_row.get("transport_level") != "high"
                    and "偏高" not in mode_text)
            set_prop(self.mode_chip, "state", "good" if good else "warning")
        else:
            set_prop(self.mode_chip, "state", "")

        scanning_node = job.get("current") if running else None
        node = scanning_node or report.get("current")
        self.node_caption.setText("本轮开始时的线路" if scanning_node else "当前主线 · 上次确认")
        self.current_lbl.setText(node or "尚无检测记录")
        hold = report.get("manual_until", 0)
        if node and hold > time.time():
            self.current_lbl.setToolTip(f"{node}\n手动选线保护至 {clock(hold)}")
        else:
            self.current_lbl.setToolTip(node or "")

        checked = report.get("checked")
        standby = report.get("standby")
        fresh = standby if (standby and time.time() - (checked or 0) <= ranking.PAIR_GAP_SECONDS) else None
        self.standby_lbl.setText(fresh or "待确认")
        self.standby_lbl.setToolTip(fresh or "本轮尚无近期复核达标的备用线路记录。")

        if checked:
            last = time.localtime(checked)
            same_day = last[:3] == time.localtime()[:3]
            when = time.strftime("%H:%M" if same_day else "%m-%d %H:%M", last)
        else:
            when = "—"
        self.checked_lbl.setText("最近检测　" + when)
        self.checked_lbl.setToolTip(clock(checked))

        full_ok, full_total = report.get("full_ok"), report.get("last_full_count")
        self.pass_count_lbl.setText(
            f"全检通过 {full_ok} / {full_total}" if full_ok is not None and full_total else "等待全检"
        )
        self.pass_count_lbl.setToolTip(f"最近全检　{clock(report.get('last_full'))}")

        err = storage.read_json("error.json")
        msg = ""
        if err and err.get("preset", "gemini") == self.preset and err.get("message"):
            msg = f"上次检测未完成（{clock(err.get('ts'))}）　{err.get('message', '')}"
        if not msg:
            msg = "\n".join(filter(None, (report.get("switch_error"), report.get("refresh_warning"))))
        self.notice.setText(msg)
        self.notice.setVisible(bool(msg))

        self.progress_box.setVisible(bool(job))
        if job:
            total = job.get("total", 0)
            done = job.get("done", 0)
            spec = PRESETS.get(job_preset)
            prefix = spec.title if spec else "检测中"
            if total > 0:
                self.progress.setRange(0, total)
                self.progress.setValue(min(done, total))
                pct = f"{(done / total) * 100:.1f}".removesuffix(".0") + "%"
                self.progress_lbl.setText(f"{prefix}　{job.get('phase', '检测中')}　{pct}")
                self.progress_box.setToolTip(f"本阶段已完成 {done} / {total}")
            else:
                self.progress.setRange(0, 0)
                self.progress_lbl.setText(f"{prefix}　{job.get('phase', '检测中')}")
                self.progress_box.setToolTip("")

        preview = running and not report.get("table") and job.get("line_count") is not None
        self.ranking_title.setText("最近测完的线路" if preview else "线路排名")
        if preview:
            self.pass_count_lbl.setText("")
        elif running and report.get("table"):
            self.pass_count_lbl.setText("显示上次检测结果")
        self.pick_btn.setVisible(bool(report.get("table")))

        progress_key = (job.get("started"), job.get("done")) if preview else None
        key = (self.preset, report.get("checked"), report.get("current"), progress_key)
        if key != self.report_key:
            self._rebuild({"table": job.get("recent", [])} if preview else report)
            if preview:
                self.count_lbl.setText(f"共 {job['line_count']} 条线路")
            self.report_key = key

    def _rebuild(self, report):
        selected = self._selected_name() or report.get("current")
        table = report.get("table", [])
        skipped = report.get("skipped", {})
        self.pick_rows = {
            r["name"]: r["signature"]
            for r in table
            if r.get("signature") and r["name"] != report.get("current")
        }
        self.pick_context = report.get("context")
        self.details.clear()
        self.count_lbl.setText(
            f"{len(table)} 条线路" + (f" · {len(skipped)} 项跳过" if skipped else "")
        )

        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        self.table.setUpdatesEnabled(False)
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
            mult = row.get("multiplier")
            if mult is None:
                mult = ranking.node_multiplier(row["name"])
            if mult != 1.0:
                status += " · " + ranking.format_multiplier(mult)
            rate = row.get("rate")
            pair = slot_values(row) or (None, None)
            desc = error_text(row["error"]) if row.get("error") else status
            if row.get("error") and mult != 1.0:
                desc += " · 倍率 " + ranking.format_multiplier(mult)
            if row.get("source"):
                desc = f"订阅「{row['source']}」 · " + desc
            if row.get("retrans") is not None:
                desc += f" · TCP 重传字节占比 {row['retrans']:.1%}（{row.get('transport_samples', 0)} 轮）"
            self.details[row["name"]] = desc

            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setItem(r, 0, _NumericItem(row["name"], row["name"], left))
            self.table.setItem(r, 1, _NumericItem(status, status, left))
            self.table.setItem(r, 2, _NumericItem("—" if rate is None else f"{rate:.0%}", -1 if rate is None else rate, right))
            self.table.setItem(r, 3, _NumericItem(duration(pair[0]), float("inf") if pair[0] is None else pair[0], right))
            self.table.setItem(r, 4, _NumericItem(duration(pair[1]), float("inf") if pair[1] is None else pair[1], right))
            self.table.setItem(r, 5, _NumericItem(str(samples), samples, right))
        for name, detail in skipped.items():
            self.details[name] = str(detail)
            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setItem(r, 0, _NumericItem(name, name, left))
            self.table.setItem(r, 1, _NumericItem("未参与", "zzz", left))
            for col in range(2, 6):
                self.table.setItem(r, col, _NumericItem("—", float("inf"), right))
        self.table.setSortingEnabled(True)
        self.table.setUpdatesEnabled(True)
        if selected:
            for r in range(self.table.rowCount()):
                if self.table.item(r, 0).text() == selected:
                    self.table.selectRow(r)
                    break
        self._selection_changed()


class ClaudeDetailPage(QWidget):
    """Claude route / desktop / browser environment inspection page matching Linux detail_view.py."""

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.node = None
        self.scope = "route"
        self.data = {}
        self.empty_text = "暂无检测记录"
        self._render_key = None

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(14)

        root.addWidget(make_label("Claude 环境检测", "pageTitle"))

        scope_bar = QHBoxLayout()
        scope_bar.setSpacing(12)
        self.scope_seg = SegmentedControl(
            [("route", "线路出口"), ("desktop", "桌面网络对照"), ("browser", "本机浏览器")],
            style="pill",
        )
        self.scope_seg.changed.connect(self._scope_changed)
        scope_bar.addWidget(self.scope_seg)
        scope_bar.addStretch()
        self.route_lbl = ElidedLabel("", "muted")
        self.route_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        scope_bar.addWidget(self.route_lbl, 1)
        root.addLayout(scope_bar)

        self.warning = make_label("", "warning")
        self.warning.setVisible(False)
        root.addWidget(self.warning)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.body_widget = QWidget()
        self.body_widget.setObjectName("FerryPageBody")
        self.body_lay = QVBoxLayout(self.body_widget)
        self.body_lay.setContentsMargins(0, 0, 0, 0)
        self.body_lay.setSpacing(14)
        scroll.setWidget(self.body_widget)
        root.addWidget(scroll, 1)

    def _scope_changed(self, key):
        if key != self.scope:
            self.scope = key
            self._render_key = None
            self.refresh()

    def _clear_body(self):
        while self.body_lay.count():
            item = self.body_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                self._clear_layout(item.layout())

    def _clear_layout(self, lay):
        while lay.count():
            item = lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                self._clear_layout(item.layout())

    def refresh(self, node=None):
        if node is not None:
            self.node = node
        report = storage.read_report("claude")
        checks = report.get("claude_checks") or {}
        main = report.get("current")
        last_choice = max(report.get("checked") or 0, (report.get("last_change") or {}).get("ts") or 0)
        if checks.get("desktop_choice") and (not main or (checks.get("updated") or 0) > last_choice):
            main = checks["desktop_choice"]
        active_node = self.node or main
        self.data = {
            "trace": (checks.get("routes") or {}).get(active_node) or {},
            "route": (checks.get("route_pages") or {}).get(active_node) or {},
            "desktop": checks.get("browser_network") or {},
            "browser": checks.get("browser") or {},
        }
        issue = checks.get("issue") or ""
        self.warning.setText(issue)
        self.warning.setVisible(bool(issue))
        self.route_lbl.setText(active_node or "")
        self.route_lbl.setToolTip(active_node or "")
        configured = subscription.enabled() or route_tool.control.verge_configured()
        if not configured:
            self.empty_text = "请先添加订阅，再进行环境检测。"
        elif subscription.stopped():
            self.empty_text = "请先启动代理，再进行环境检测。"
        else:
            self.empty_text = "暂无检测记录"
        render_key = (self.scope, active_node, self.data, self.empty_text, issue)
        if render_key != self._render_key:
            self._render_key = render_key
            self._render()

    def _stamp(self, record):
        t = record.get("checked")
        return datetime.fromtimestamp(t).strftime("%m-%d %H:%M") if isinstance(t, (int, float)) and t else ""

    def _render(self):
        self._clear_body()
        self.route_lbl.setVisible(self.scope == "route" and bool(self.route_lbl.text()))
        record = self.data.get(self.scope) or {}
        if not record and not (self.scope == "route" and self.data.get("trace")):
            self.body_lay.addWidget(make_label(self.empty_text, "muted"))
            self.body_lay.addStretch()
            return

        fields = {item["label"]: item["value"] for item in record.get("items", []) if "label" in item and "value" in item}
        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(10)

        def add_metric(caption, value, detail=None):
            card, lay = make_card((14, 13, 14, 13), 6, role="card")
            lay.addWidget(make_label(caption, "kicker", wrap=False))
            num = make_label(str(value), "number", wrap=False)
            num.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            lay.addWidget(num)
            if detail:
                lay.addWidget(make_label(detail, "kicker", wrap=False))
            metrics_row.addWidget(card, 1)

        score = record.get("score")
        score_text = f"{score}/100" if score is not None else ("待检测" if not record else "未取得")
        if self.scope == "browser":
            add_metric("浏览器环境风险参考分", score_text, self._stamp(record))
            add_metric("已取得分项", f"{len(fields)} / 12" if record else "待检测")
        else:
            add_metric("出口信任参考分", score_text, self._stamp(record))
            add_metric("DNS", fields.get("DNS 泄露检测", "待检测" if not record else "未取得"))
            add_metric("WebRTC", fields.get("WebRTC UDP 泄露检测", "待检测" if not record else "未取得"))
        self.body_lay.addLayout(metrics_row)

        excluded = {"DNS 泄露检测", "WebRTC UDP 泄露检测"}
        if self.scope == "route":
            identity = {"地区", "城市", "IP 属性", "ASN", "运营商"}
            pair = QHBoxLayout()
            pair.setSpacing(12)
            pair.addWidget(self._section_card("线路出口", self.data.get("trace") or {}, set()), 1)
            pair.addWidget(self._section_card("出口属性", record, set(fields.keys()) - identity), 1)
            self.body_lay.addLayout(pair)
            excluded |= identity
        title = {"route": "网络属性", "desktop": "桌面默认网络", "browser": "浏览器环境分项"}[self.scope]
        if self.scope != "route" or (set(fields.keys()) - excluded):
            self.body_lay.addWidget(self._section_card(title, record, excluded, show_summary=self.scope != "route"))
        self.body_lay.addStretch()

    def _section_card(self, name, record, skip, show_summary=True):
        card, lay = make_card((0, 0, 0, 0), 0, role="card")
        head = QFrame()
        head.setProperty("role", "sectionHead")
        h_lay = QHBoxLayout(head)
        h_lay.setContentsMargins(16, 11, 16, 11)
        h_lay.addWidget(make_label(name, "sectionTitle", wrap=False))
        h_lay.addStretch()
        labels = {"ok": "已取得结果", "partial": "部分完成", "unavailable": "暂不可用", "rate-limited": "暂时限流"}
        state = labels.get(record.get("status"), "") if record else "待检测"
        h_lay.addWidget(make_label(" · ".join(v for v in (state, self._stamp(record)) if v), "kicker", wrap=False))
        lay.addWidget(head)

        if show_summary and record.get("status") != "ok" and record.get("summary"):
            note = make_label(record["summary"], "muted")
            note.setContentsMargins(16, 8, 16, 8)
            lay.addWidget(note)

        rows = [r for r in record.get("items", []) if r.get("label") and r["label"] not in skip]
        for idx, r in enumerate(rows):
            row_w = QWidget()
            r_lay = QHBoxLayout(row_w)
            r_lay.setContentsMargins(16, 8, 16, 8)
            r_lay.setSpacing(18)
            cap = make_label(r["label"], "muted", wrap=False)
            cap.setFixedWidth(140)
            val = make_label(str(r.get("value", "—")))
            val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            r_lay.addWidget(cap)
            r_lay.addWidget(val, 1)
            lay.addWidget(row_w)
            if idx + 1 < len(rows):
                lay.addWidget(make_divider())
        return card


class SourcesPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.busy = False
        self.syncing = False
        self.stamp = object()
        self._toggling = set()
        self._row_switches = {}
        self._row_buttons = {}

        outer, layout = _scroll_page("订阅管理")
        top_layout = QVBoxLayout(self)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(outer)

        # Card 1: Add subscription with Linux-style segmented switcher (URL / 文件 / 二维码)
        add_card, add_lay = make_card((16, 15, 16, 15), 12, role="panelPad")
        add_lay.addWidget(make_label("添加订阅", "sectionTitle"))
        self.name_input = QLineEdit()
        self.name_input.setMaxLength(40)
        self.name_input.setPlaceholderText("订阅名称（可选）")
        add_lay.addWidget(self.name_input)

        seg_row = QHBoxLayout()
        self.method_seg = SegmentedControl([("url", "URL"), ("file", "文件"), ("qr", "二维码")], style="pill")
        self.method_seg.changed.connect(self._switch_method)
        seg_row.addWidget(self.method_seg)
        seg_row.addStretch()
        add_lay.addLayout(seg_row)

        self.method_stack = QStackedWidget()
        # URL page
        url_page = QWidget()
        url_lay = QHBoxLayout(url_page)
        url_lay.setContentsMargins(0, 0, 0, 0)
        url_lay.setSpacing(8)
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("粘贴 Clash / Mihomo 订阅链接")
        self.url_input.textChanged.connect(self._sync_add_enabled)
        self.url_input.returnPressed.connect(self._import_url)
        self.add_url_btn = QPushButton("添加订阅")
        self.add_url_btn.setProperty("role", "primary")
        self.add_url_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_url_btn.setEnabled(False)
        self.add_url_btn.clicked.connect(self._import_url)
        url_lay.addWidget(self.url_input, 1)
        url_lay.addWidget(self.add_url_btn)
        self.method_stack.addWidget(url_page)

        # File page
        file_page = QWidget()
        file_lay = QHBoxLayout(file_page)
        file_lay.setContentsMargins(0, 0, 0, 0)
        self.add_file_btn = QPushButton("选择 YAML 配置文件")
        self.add_file_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_file_btn.clicked.connect(self._import_file)
        file_lay.addWidget(self.add_file_btn)
        file_lay.addStretch()
        self.method_stack.addWidget(file_page)

        # QR page
        qr_page = QWidget()
        qr_lay = QHBoxLayout(qr_page)
        qr_lay.setContentsMargins(0, 0, 0, 0)
        self.add_qr_btn = QPushButton("选择二维码图片")
        self.add_qr_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.add_qr_btn.clicked.connect(self._import_qr)
        qr_lay.addWidget(self.add_qr_btn)
        qr_lay.addStretch()
        self.method_stack.addWidget(qr_page)

        add_lay.addWidget(self.method_stack)
        layout.addWidget(add_card)

        # Card 2: Subscription list with separators and quota progress bars
        list_card, list_lay = make_card((16, 15, 16, 15), 12, role="panelPad")
        list_head = QHBoxLayout()
        self.summary_lbl = make_label("已添加的订阅 · 0", "sectionTitle", wrap=False)
        list_head.addWidget(self.summary_lbl)
        list_head.addStretch()
        self.refresh_all_btn = QPushButton("更新全部")
        self.refresh_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_all_btn.clicked.connect(lambda: self._run_source("refresh", None, None))
        list_head.addWidget(self.refresh_all_btn)
        list_lay.addLayout(list_head)

        self.list_container = QVBoxLayout()
        self.list_container.setSpacing(10)
        list_lay.addLayout(self.list_container)
        layout.addWidget(list_card)

        self.feedback = make_label("", "muted")
        layout.addWidget(self.feedback)
        layout.addStretch()

    def _switch_method(self, key):
        idx = {"url": 0, "file": 1, "qr": 2}.get(key, 0)
        self.method_stack.setCurrentIndex(idx)

    def _sync_add_enabled(self):
        self.add_url_btn.setEnabled(not self.busy and bool(self.url_input.text().strip()))

    def _import_url(self):
        url = self.url_input.text().strip()
        if not url:
            return
        name = self.name_input.text().strip() or None
        self._run_source("import", url, name)

    def _import_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 YAML 配置文件", "", "YAML 配置 (*.yaml *.yml);;所有文件 (*)")
        if path:
            self._run_source("import-file", path, self.name_input.text().strip() or None)

    def _import_qr(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择二维码图片", "", "PNG / JPEG 图片 (*.png *.jpg *.jpeg);;所有文件 (*)")
        if path:
            self._run_source("import-qr", path, self.name_input.text().strip() or None)

    def _remove(self, label):
        reply = QMessageBox.question(self, "移除订阅", f"确定移除订阅「{label}」？")
        if reply == QMessageBox.StandardButton.Yes:
            self._run_source("remove", None, label)

    def _toggle_source(self, label, enabled):
        if self.syncing or self.busy or label in self._toggling:
            return
        if not enabled and not any(sw.isChecked() for lbl, sw in self._row_switches.items() if lbl != label):
            sw = self._row_switches.get(label)
            if sw is not None:
                self.syncing = True
                try:
                    sw.setChecked(True)
                finally:
                    self.syncing = False
            self.feedback.setText("至少需要保留一份参与选线的订阅；如需暂停代理请点击右上角「停止代理」。")
            return
        self._toggling.add(label)
        self._sync_controls()
        self.feedback.setText("正在启用订阅参与选线…" if enabled else "正在暂停订阅参与选线…")

        def run():
            return route_tool.change_source("enable" if enabled else "disable", None, label)

        def done(ok, value):
            self._toggling.discard(label)
            if ok:
                self.feedback.setText(str(value))
            else:
                self.feedback.setText(str(value) if isinstance(value, route_tool.control.ControlError) else "订阅操作未完成。")
            if not self._toggling:
                self.stamp = object()
                self.refresh()
                self.owner.refresh_all()
            else:
                self._sync_controls()

        self.owner.bridge.run(run, done)

    def apply_theme(self, mode):
        for sw in self._row_switches.values():
            sw.set_theme_mode(mode)

    def _run_source(self, action, url, name):
        if self.busy:
            return
        self.busy = True
        self._sync_controls()
        self.feedback.setText("正在移除订阅…" if action == "remove" else "正在处理订阅…")

        def run():
            return route_tool.change_source(action, url, name)

        def done(ok, value):
            self.busy = False
            self._sync_controls()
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

    def _sync_controls(self):
        idle = not self.busy
        self.add_url_btn.setEnabled(idle and bool(self.url_input.text().strip()))
        for btn in (self.add_file_btn, self.add_qr_btn):
            btn.setEnabled(idle)
        self.refresh_all_btn.setEnabled(idle and bool(self._row_switches))
        for lbl, sw in self._row_switches.items():
            row_busy = self.busy or lbl in self._toggling
            sw.setEnabled(not row_busy)
            sw.setToolTip("参与选线：关闭后保留订阅记录，但不参与测速与自动选线")
            for btn in self._row_buttons.get(lbl, ()):
                btn.setEnabled(not row_busy)

    def _set_enabled(self, enabled):
        self.busy = not enabled
        self._sync_controls()

    def refresh(self):
        if self._toggling:
            return
        path = subscription.directory() / "source.json"
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        doc = _cached_source_doc()
        sources = doc.get("sources", [])
        try:
            active_follow = subscription.general_follow()
        except Exception:
            active_follow = ""
        view_stamp = (
            stamp,
            active_follow,
            tuple((s["id"], subscription.source_enabled(s)) for s in sources),
            tuple(sorted(doc.get("excluded", {}).items())),
            tuple(sorted(doc.get("all_unavailable", {}).items())),
        )
        if view_stamp == self.stamp:
            return
        self.stamp = view_stamp
        self._row_switches.clear()
        self._row_buttons.clear()
        while self.list_container.count():
            item = self.list_container.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        excluded = doc.get("excluded", {})
        auto_paused = sum(1 for reason in excluded.values() if reason != "disabled")
        manual_paused = sum(1 for reason in excluded.values() if reason == "disabled")
        summary = f"已添加的订阅 · {len(sources)}"
        parts = []
        if auto_paused:
            parts.append(f"已自动暂停 {auto_paused} 份")
        if manual_paused:
            parts.append(f"已手动暂停 {manual_paused} 份")
        if parts:
            summary += "（" + "，".join(parts) + "）"
        self.summary_lbl.setText(summary)
        self.refresh_all_btn.setEnabled(bool(sources) and not self.busy)
        if not sources:
            self.list_container.addWidget(make_label("暂无订阅", "muted"))
            return

        theme_mode = getattr(self.owner, "theme_mode", "system")
        self.syncing = True
        try:
            for idx, src in enumerate(sources):
                if idx:
                    self.list_container.addWidget(make_divider())
                row_w = QWidget()
                r_lay = QHBoxLayout(row_w)
                r_lay.setContentsMargins(0, 2, 0, 2)
                r_lay.setSpacing(10)

                col = QVBoxLayout()
                col.setSpacing(4)
                col.addWidget(ElidedLabel(src["label"], "navName"))
                status_note = subscription.source_status_note(doc, src)
                if status_note:
                    col.addWidget(make_label(status_note, "warning"))
                quota, expiry, fraction = _quota_summary(src.get("usage", {}))
                col.addWidget(make_label(quota, "muted"))
                if fraction is not None:
                    bar = QProgressBar()
                    bar.setProperty("role", "quota")
                    bar.setTextVisible(False)
                    bar.setRange(0, 1000)
                    bar.setValue(int(round(fraction * 1000)))
                    bar.setToolTip(f"已用 {fraction:.1%}")
                    col.addWidget(bar)
                kind = "本地文件" if "path" in src else "订阅链接"
                detail = f"{expiry} · {kind} · {len(src['nodes'])} 条线路 · 更新于 {clock(src['updated'])}"
                warn = subscription.refresh_warning(src)
                if warn:
                    detail += "\n" + warn
                col.addWidget(make_label(detail, "kicker"))
                r_lay.addLayout(col, 1)

                is_enabled = subscription.source_enabled(src)
                toggle_wrap = QWidget()
                t_lay = QHBoxLayout(toggle_wrap)
                t_lay.setContentsMargins(0, 0, 4, 0)
                t_lay.setSpacing(6)
                t_lay.addWidget(make_label("参与选线", "kicker", wrap=False))
                sw = ToggleSwitch()
                sw.set_theme_mode(theme_mode)
                sw.setChecked(is_enabled)
                sw.setEnabled(not self.busy)
                sw.setToolTip("参与选线：关闭后保留订阅记录，但不参与测速与自动选线")
                sw.toggled.connect(lambda checked, lbl=src["label"]: self._toggle_source(lbl, checked))
                t_lay.addWidget(sw)
                self._row_switches[src["label"]] = sw

                upd = QPushButton("更新")
                upd.setCursor(Qt.CursorShape.PointingHandCursor)
                upd.setEnabled(not self.busy)
                upd.clicked.connect(lambda _=False, lbl=src["label"]: self._run_source("refresh", None, lbl))
                rem = QPushButton("移除")
                rem.setCursor(Qt.CursorShape.PointingHandCursor)
                rem.setEnabled(not self.busy)
                rem.clicked.connect(lambda _=False, lbl=src["label"]: self._remove(lbl))
                self._row_buttons[src["label"]] = (upd, rem)
                r_lay.addWidget(toggle_wrap, 0, Qt.AlignmentFlag.AlignVCenter)
                r_lay.addWidget(upd, 0, Qt.AlignmentFlag.AlignVCenter)
                r_lay.addWidget(rem, 0, Qt.AlignmentFlag.AlignVCenter)
                self.list_container.addWidget(row_w)
        finally:
            self.syncing = False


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

        # Two-column card layout matching Linux proxy.png
        columns = QHBoxLayout()
        columns.setSpacing(14)

        left_col = QVBoxLayout()
        left_col.setSpacing(14)

        # Left card 1: 接入地址
        addr_card, addr_lay = make_card((16, 15, 16, 15), 11, role="panelPad")
        addr_lay.addWidget(make_label("接入地址", "sectionTitle"))
        addr_row = QHBoxLayout()
        addr_row.setSpacing(12)
        self.addr_lbl = make_label("127.0.0.1:8899", "heroTitle", wrap=False)
        self.addr_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.copy_btn = QPushButton("复制地址")
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.clicked.connect(self._copy_address)
        addr_row.addWidget(self.addr_lbl)
        addr_row.addWidget(self.copy_btn)
        addr_row.addStretch()
        addr_lay.addLayout(addr_row)
        self.proxy_mode_lbl = make_label("独立订阅 · 尚未启用", "kicker")
        addr_lay.addWidget(self.proxy_mode_lbl)
        self.copy_feedback = make_label("", "muted")
        self.copy_feedback.setVisible(False)
        addr_lay.addWidget(self.copy_feedback)
        left_col.addWidget(addr_card)

        # Left card 2: 系统代理与分流
        desk_card, desk_lay = make_card((16, 15, 16, 15), 12, role="panelPad")
        desk_lay.addWidget(make_label("系统代理与分流", "sectionTitle"))
        self.desktop_status = make_label("等待确认状态", "muted")
        desk_lay.addWidget(self.desktop_status)
        desk_lay.addWidget(make_divider())
        follow_row = QHBoxLayout()
        follow_row.setSpacing(10)
        follow_row.addWidget(make_label("非大陆流量", wrap=False))
        self.follow_combo = FerryComboBox()
        self.follow_combo.setMinimumWidth(190)
        for key, label in (("gemini", "跟随 Gemini"), ("claude", "跟随 Claude"), ("openai", "跟随 GPT / Codex")):
            self.follow_combo.addItem(label, key)
        self.follow_combo.setToolTip("大陆和局域网直连；非大陆普通流量可跟随某个 AI 服务，也可独立走低倍率、指定订阅或单个节点。")
        self.follow_combo.currentIndexChanged.connect(self._follow_changed)
        follow_row.addWidget(self.follow_combo)
        follow_row.addStretch()
        desk_lay.addLayout(follow_row)

        self.follow_node_wrap = QWidget()
        fn_lay = QHBoxLayout(self.follow_node_wrap)
        fn_lay.setContentsMargins(0, 0, 0, 0)
        fn_lay.setSpacing(10)
        fn_lay.addWidget(make_label("普通流量节点", wrap=False))
        self.follow_node_combo = FerryComboBox()
        self.follow_node_combo.setMinimumWidth(190)
        self.follow_node_combo.currentIndexChanged.connect(self._follow_node_changed)
        fn_lay.addWidget(self.follow_node_combo, 1)
        self.follow_node_wrap.setVisible(False)
        desk_lay.addWidget(self.follow_node_wrap)

        self.follow_hint = make_label("大陆和局域网直连，其他普通流量跟随所选 AI 服务的当前线路。", "kicker")
        desk_lay.addWidget(self.follow_hint)

        self.follow_feedback = make_label("", "muted")
        self.follow_feedback.setVisible(False)
        desk_lay.addWidget(self.follow_feedback)
        left_col.addWidget(desk_card)
        left_col.addStretch()

        # Right column: 代理内核
        right_col = QVBoxLayout()
        right_col.setSpacing(14)

        core_card, core_lay = make_card((16, 15, 16, 15), 12, role="panelPad")
        core_head = QHBoxLayout()
        core_head.setSpacing(8)
        core_head.addWidget(make_label("代理内核", "sectionTitle", wrap=False))
        self.engine_chip = make_label("Mihomo", "chip", wrap=False)
        core_head.addWidget(self.engine_chip)
        core_head.addStretch()
        core_lay.addLayout(core_head)

        self.recovery_lbl = make_label("", "muted")
        core_lay.addWidget(self.recovery_lbl)

        sel_row = QHBoxLayout()
        sel_row.setSpacing(12)
        svc_box = QVBoxLayout()
        svc_box.setSpacing(4)
        svc_box.addWidget(make_label("复测服务", "kicker", wrap=False))
        self.preset_combo = FerryComboBox()
        for key, label in (("gemini", "Gemini"), ("claude", "Claude"), ("openai", "GPT / Codex")):
            self.preset_combo.addItem(label, key)
        self.preset_combo.currentIndexChanged.connect(lambda: self._clear_core_result())
        svc_box.addWidget(self.preset_combo)

        node_box = QVBoxLayout()
        node_box.setSpacing(4)
        node_box.addWidget(make_label("复测节点", "kicker", wrap=False))
        self.node_combo = FerryComboBox()
        self.node_combo.setMinimumWidth(160)
        self.node_combo.currentIndexChanged.connect(lambda: self._clear_core_result())
        node_box.addWidget(self.node_combo)
        sel_row.addLayout(svc_box)
        sel_row.addLayout(node_box, 1)
        core_lay.addLayout(sel_row)

        act_row = QHBoxLayout()
        act_row.setSpacing(8)
        self.compare_btn = QPushButton("双内核复测")
        self.compare_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.compare_btn.clicked.connect(lambda: self._core_action("compare"))
        self.use_btn = QPushButton("切换到 sing-box")
        self.use_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.use_btn.clicked.connect(lambda: self._core_action("use"))
        self.restore_btn = QPushButton("恢复 Mihomo")
        self.restore_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.restore_btn.clicked.connect(lambda: self._core_action("restore"))
        act_row.addWidget(self.compare_btn)
        act_row.addWidget(self.use_btn)
        act_row.addWidget(self.restore_btn)
        act_row.addStretch()
        core_lay.addLayout(act_row)

        self.reconnect_notice = make_label("切换内核会断开当前连接。", "kicker")
        core_lay.addWidget(self.reconnect_notice)

        self.core_result = make_label("", "muted")
        self.core_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.core_result.setVisible(False)
        core_lay.addWidget(self.core_result)

        right_col.addWidget(core_card)
        right_col.addStretch()

        columns.addLayout(left_col, 1)
        columns.addLayout(right_col, 1)
        layout.addLayout(columns)
        layout.addStretch()

    def apply_theme(self, mode):
        for combo in (self.follow_combo, self.follow_node_combo, self.preset_combo, self.node_combo):
            combo.set_theme_mode(mode)

    def _clear_core_result(self):
        if not self.syncing:
            self.core_result.setText("")
            self.core_result.setVisible(False)

    def _copy_address(self):
        text = self.addr_lbl.text()
        QApplication.clipboard().setText(text)
        self.copy_feedback.setText("已复制代理地址。")
        self.copy_feedback.setVisible(True)

    def _apply_follow(self, target):
        if not target or self.busy:
            return
        self.busy = True
        self.follow_feedback.setText("正在更新普通流量分流…")
        self.follow_feedback.setVisible(True)

        def run():
            return route_tool.desktop_operation("follow", target)

        def done(ok, value):
            self.busy = False
            msg = str(value) if ok else (str(value) if isinstance(value, RuntimeError) else "更新失败。")
            self.follow_feedback.setText(msg)
            self.follow_feedback.setVisible(bool(msg))
            self.refresh()
            self.owner.refresh_all()

        self.owner.bridge.run(run, done)

    def _follow_changed(self):
        if self.syncing or self.busy:
            return
        key = self.follow_combo.currentData()
        if not key:
            return
        if key == "node":
            self.follow_node_wrap.setVisible(self.follow_node_combo.count() > 0)
            node = self.follow_node_combo.currentData()
            if node:
                self._apply_follow("node:" + node)
        else:
            self.follow_node_wrap.setVisible(False)
            self._apply_follow(key)

    def _follow_node_changed(self):
        if self.syncing or self.busy or self.follow_combo.currentData() != "node":
            return
        node = self.follow_node_combo.currentData()
        if node:
            self._apply_follow("node:" + node)

    def _core_action(self, action):
        if self.busy:
            return
        preset = self.preset_combo.currentData()
        node = self.node_combo.currentData() or None
        self.busy = True
        self.core_result.setText("正在对照复测…" if action == "compare" else "正在切换内核…")
        self.core_result.setVisible(True)
        self.refresh()

        def run():
            return route_tool.core_operation(action, preset, node)

        def done(ok, value):
            self.busy = False
            msg = str(value) if ok else (str(value) if isinstance(value, RuntimeError) else "内核操作未完成。")
            self.core_result.setText(msg)
            self.core_result.setVisible(bool(msg))
            self.refresh()

        self.owner.bridge.run(run, done)

    def refresh(self):
        port = subscription.proxy_port()
        self.addr_lbl.setText(f"127.0.0.1:{port}")
        enabled = subscription.enabled()
        powered = self.owner.power_state == "running"
        self.proxy_mode_lbl.setText("独立订阅 · HTTP / SOCKS5" if enabled else "独立订阅 · 尚未启用")
        self.copy_btn.setEnabled(bool(enabled))

        proxy = route_tool._desktop_proxy()
        try:
            dstate = proxy.status()
        except Exception:
            dstate = "unavailable"
        if powered and enabled:
            text = {
                "on": "Ferry 已接管系统代理",
                "off": "等待接管系统代理",
                "external": "正在重新接管系统代理",
                "unavailable": "系统代理设置暂不可用",
            }.get(dstate, "代理运行中")
        elif not enabled:
            text = "请先在「订阅管理」添加订阅"
        else:
            text = "代理已停止"
        self.desktop_status.setText(text)

        self.syncing = True
        try:
            doc = _cached_source_doc()
            options = subscription.general_follow_options(doc)
            existing_opts = [(self.follow_combo.itemData(i), self.follow_combo.itemText(i))
                             for i in range(self.follow_combo.count())]
            if existing_opts != options:
                self.follow_combo.clear()
                for key, lbl in options:
                    self.follow_combo.addItem(lbl, key)
            try:
                cur_follow = subscription.general_follow()
            except Exception:
                cur_follow = "gemini"
            mode = "node" if isinstance(cur_follow, str) and cur_follow.startswith("node:") else cur_follow
            node_target = cur_follow[5:] if mode == "node" else ""
            idx = self.follow_combo.findData(mode)
            if idx < 0:
                idx = self.follow_combo.findData("gemini")
            if idx >= 0:
                self.follow_combo.setCurrentIndex(idx)

            all_names = [n["name"] for n in subscription.all_proxy_nodes(doc)] if doc else []
            existing_fn = [self.follow_node_combo.itemData(i) for i in range(self.follow_node_combo.count())]
            if existing_fn != all_names:
                prev_fn = self.follow_node_combo.currentData()
                self.follow_node_combo.clear()
                for n in all_names:
                    self.follow_node_combo.addItem(n, n)
                pos = self.follow_node_combo.findData(node_target or prev_fn)
                if pos >= 0:
                    self.follow_node_combo.setCurrentIndex(pos)
            elif node_target:
                pos = self.follow_node_combo.findData(node_target)
                if pos >= 0:
                    self.follow_node_combo.setCurrentIndex(pos)
            self.follow_node_wrap.setVisible(mode == "node" and bool(all_names))
            if mode == "low_cost":
                hint = "自动在可用低倍率节点中择优并故障切换，与 AI 专线分开计费。"
            elif isinstance(mode, str) and mode.startswith("source:"):
                hint = "自动在该订阅内择优并故障切换；即使该订阅暂停了 AI 选线仍可单独用于普通流量。"
            elif mode == "node":
                hint = "非大陆普通流量固定走所选节点，AI 服务仍按各自独立线路运行。"
            else:
                hint = "大陆和局域网直连，其他普通流量跟随所选 AI 服务的当前线路。"
            self.follow_hint.setText(hint)

            names = [n["name"] for n in doc.get("nodes", [])]
            existing = [self.node_combo.itemData(i) for i in range(self.node_combo.count())]
            if existing != ["", *names]:
                cur = self.node_combo.currentData()
                self.node_combo.clear()
                self.node_combo.addItem("当前节点", "")
                for n in names:
                    self.node_combo.addItem(n, n)
                pos = self.node_combo.findData(cur)
                if pos >= 0:
                    self.node_combo.setCurrentIndex(pos)
        finally:
            self.syncing = False

        engine = subscription.engine_state()["name"]
        other = "sing-box" if engine == "mihomo" else "Mihomo"
        self.engine_chip.setText("Mihomo" if engine == "mihomo" else engine)
        rec = storage.read_json("core-recovery.json")
        auto_txt = "后台自动接管已启用" if enabled and route_tool.auto_core_enabled() else "后台自动接管未启用"
        if rec.get("reason"):
            auto_txt += f" · {clock(rec.get('last'))} {rec['reason']}"
        self.recovery_lbl.setText(auto_txt)

        free = bool(powered and enabled and not self.busy)
        self.follow_combo.setEnabled(free)
        self.follow_node_combo.setEnabled(free and self.follow_node_combo.count() > 0)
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
        self._file_stamp = None
        self._last_query = None
        self._cached_rows = []
        self._cached_online = False
        self._cached_checked = 0
        self._cached_live = False
        self._rendered = None
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        root.addWidget(make_label("最近连接", "pageTitle"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索应用、域名或线路")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.refresh)
        root.addWidget(self.search)

        self.meta_lbl = make_label("等待本地代理连接记录 · 近 24 小时 0 条", "kicker")
        self.meta_lbl.setToolTip(f"每秒采样，短连接可能略过。最多保留 {connection_history.MAX_ROWS} 条记录。")
        root.addWidget(self.meta_lbl)

        table_card, table_lay = make_card((0, 0, 0, 0), 0, role="card")
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["最近活动", "应用", "实际线路", "目标域名 / IP", "策略组", "连接状态"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        hdr = self.table.horizontalHeader()
        hdr.setHighlightSections(False)
        hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        for col, mode, width in (
            (0, QHeaderView.ResizeMode.Interactive, 86),
            (1, QHeaderView.ResizeMode.Interactive, 124),
            (2, QHeaderView.ResizeMode.Stretch, 160),
            (3, QHeaderView.ResizeMode.Stretch, 180),
            (4, QHeaderView.ResizeMode.Interactive, 112),
            (5, QHeaderView.ResizeMode.Interactive, 76),
        ):
            hdr.setSectionResizeMode(col, mode)
            if mode == QHeaderView.ResizeMode.Interactive:
                self.table.setColumnWidth(col, width)
        table_lay.addWidget(self.table, 1)
        root.addWidget(table_card, 1)

    def refresh(self):
        now = int(time.time())
        path = storage.state_dir() / connection_history.FILE
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        query = self.search.text().strip().casefold()
        live = bool(self._cached_online and now - self._cached_checked <= 18)
        if stamp == self._file_stamp and query == self._last_query and live == self._cached_live:
            return
        if stamp != self._file_stamp:
            data = storage.read_json(connection_history.FILE)
            self._cached_online = bool(data.get("online"))
            self._cached_checked = data.get("checked", 0) or 0
            self._cached_rows = connection_history.recent(data.get("rows", []), now)
            self._file_stamp = stamp
            live = bool(self._cached_online and now - self._cached_checked <= 18)
        self._cached_live = live
        self._last_query = query

        rows = self._cached_rows
        if query:
            rows = [
                r for r in rows
                if query in f"{r.get('app','')} {r.get('host','')} {r.get('route','')} {r.get('group','')}".casefold()
            ]
        live = self._cached_live
        self.meta_lbl.setText(("正在记录" if live else "等待本地代理连接记录") + f" · 近 24 小时 {len(rows)} 条")

        today = datetime.fromtimestamp(now).date()
        rendered = []
        for row in rows:
            last = datetime.fromtimestamp(row.get("last") or now)
            when = last.strftime("%H:%M:%S" if last.date() == today else "%m-%d %H:%M")
            app = row.get("app", "未识别")
            if row.get("basis") == "inferred":
                app += "（推断）"
            if row.get("app") == connection_history.RELAY[0]:
                app = "旧端口 · 应用未识别"
            state = ("连接中" if live else "上次可见") if row.get("active") else "已结束"
            tip = f"{app}  ·  {row.get('host', '')}\n{row.get('group', '')}  ·  {row.get('route', '')}"
            rendered.append((when, app, row.get("route", ""), row.get("host", ""), row.get("group", ""), state, tip))
        if rendered == self._rendered:
            return
        self._rendered = rendered

        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(rendered))
            for i, entry in enumerate(rendered):
                tip = entry[6]
                for col in range(6):
                    text = str(entry[col])
                    item = self.table.item(i, col)
                    if item is None:
                        item = QTableWidgetItem(text)
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                        self.table.setItem(i, col, item)
                    elif item.text() != text:
                        item.setText(text)
                    if item.toolTip() != tip:
                        item.setToolTip(tip)
        finally:
            self.table.setUpdatesEnabled(True)


class StatsPage(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self._busy = False
        self._loaded_key = None
        self._next_read = 0.0
        self._mode = "sources"
        self._rows = []
        self._began = None
        self._app_rows = []
        self._app_began = None
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(make_label("订阅统计", "pageTitle"))
        head.addStretch()
        self.mode_seg = SegmentedControl([("sources", "按订阅"), ("apps", "按应用")], style="outline")
        self.mode_seg.changed.connect(self._set_mode)
        head.addWidget(self.mode_seg)
        root.addLayout(head)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.days_combo = FerryComboBox()
        for days, title in ((1, "今天"), (7, "近 7 天"), (30, "近 30 天")):
            self.days_combo.addItem(title, days)
        self.days_combo.setCurrentIndex(1)
        self.days_combo.currentIndexChanged.connect(lambda: self.refresh(force=True))

        self.svc_combo = FerryComboBox()
        self.svc_combo.addItem("全部服务", "all")
        for key in PRESETS:
            self.svc_combo.addItem(SERVICE_NAMES[key], key)
        self.svc_combo.currentIndexChanged.connect(lambda: self.refresh(force=True))

        self.order_combo = FerryComboBox()
        for key, title in (("rate", "按稳定性"), ("connections", "按连接数"), ("bytes", "按流量")):
            self.order_combo.addItem(title, key)
        self.order_combo.currentIndexChanged.connect(self._render)

        self.app_svc_combo = FerryComboBox()
        self.app_svc_combo.addItem("全部流量", "all")
        for key, title in subscription_stats.APP_SCOPES.items():
            self.app_svc_combo.addItem(title, key)
        self.app_svc_combo.currentIndexChanged.connect(lambda: self.refresh(force=True))
        self.app_svc_combo.setVisible(False)

        self.app_order_combo = FerryComboBox()
        for key, title in (("bytes", "按总流量"), ("download", "按下载"), ("upload", "按上传"), ("connections", "按连接数")):
            self.app_order_combo.addItem(title, key)
        self.app_order_combo.currentIndexChanged.connect(self._render)
        self.app_order_combo.setVisible(False)

        bar.addWidget(self.days_combo)
        bar.addWidget(self.svc_combo)
        bar.addWidget(self.order_combo)
        bar.addWidget(self.app_svc_combo)
        bar.addWidget(self.app_order_combo)
        bar.addStretch()
        root.addLayout(bar)

        # Two leader summary cards matching Linux SubscriptionStatsView
        summaries = QHBoxLayout()
        summaries.setSpacing(12)
        c1, l1 = make_card((16, 14, 16, 14), 8, role="panelPad")
        self.card1_title = make_label("检测成功率领先", "kicker", wrap=False)
        l1.addWidget(self.card1_title)
        self.stable_lbl = ElidedLabel("等待可比较的样本", "sectionTitle")
        l1.addWidget(self.stable_lbl)
        summaries.addWidget(c1, 1)

        c2, l2 = make_card((16, 14, 16, 14), 8, role="panelPad")
        self.card2_title = make_label("连接数最多", "kicker", wrap=False)
        l2.addWidget(self.card2_title)
        self.used_lbl = ElidedLabel("本期暂无新连接", "sectionTitle")
        l2.addWidget(self.used_lbl)
        summaries.addWidget(c2, 1)
        root.addLayout(summaries)

        table_card, table_lay = make_card((0, 0, 0, 0), 0, role="card")
        self.table_stack = QStackedWidget()
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["订阅", "双端成功率", "检测轮数", "检测节点", "检测天数", "连接数", "代理流量"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        hdr = self.table.horizontalHeader()
        hdr.setHighlightSections(False)
        hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in ((1, 96), (2, 82), (3, 82), (4, 82), (5, 76), (6, 98)):
            hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(col, width)
        self.table_stack.addWidget(self.table)

        self.app_table = QTableWidget(0, 6)
        self.app_table.setHorizontalHeaderLabels(["应用", "总流量", "占比", "下载", "上传", "连接数"])
        self.app_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.app_table.setShowGrid(False)
        self.app_table.setWordWrap(False)
        self.app_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.app_table.verticalHeader().setVisible(False)
        self.app_table.verticalHeader().setDefaultSectionSize(34)
        app_hdr = self.app_table.horizontalHeader()
        app_hdr.setHighlightSections(False)
        app_hdr.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        app_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col, width in ((1, 108), (2, 76), (3, 104), (4, 98), (5, 80)):
            app_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
            self.app_table.setColumnWidth(col, width)
        self.table_stack.addWidget(self.app_table)
        self.table_stack.setCurrentWidget(self.table)
        table_lay.addWidget(self.table_stack, 1)
        root.addWidget(table_card, 1)

        self.summary_lbl = make_label("", "kicker")
        root.addWidget(self.summary_lbl)

    def _set_mode(self, mode):
        if mode not in ("sources", "apps") or mode == self._mode:
            return
        self._mode = mode
        is_apps = mode == "apps"
        self.svc_combo.setVisible(not is_apps)
        self.order_combo.setVisible(not is_apps)
        self.app_svc_combo.setVisible(is_apps)
        self.app_order_combo.setVisible(is_apps)
        self.table_stack.setCurrentWidget(self.app_table if is_apps else self.table)
        self._loaded_key = None
        self.refresh(force=True)

    def apply_theme(self, mode):
        for combo in (self.days_combo, self.svc_combo, self.order_combo, self.app_svc_combo, self.app_order_combo):
            combo.set_theme_mode(mode)

    def refresh(self, force=False):
        if not subscription.enabled():
            self._rows, self._began = [], None
            self._app_rows, self._app_began = [], None
            self.table.setRowCount(0)
            self.app_table.setRowCount(0)
            if self._mode == "apps":
                self.card1_title.setText("流量最高应用")
                self.card2_title.setText("本期代理总流量")
                self.stable_lbl.setText("本期暂无流量记录")
                self.used_lbl.setText("0 B")
            else:
                self.card1_title.setText("检测成功率领先")
                self.card2_title.setText("连接数最多")
                self.stable_lbl.setText("等待可比较的样本")
                self.used_lbl.setText("本期暂无新连接")
            self.summary_lbl.setText("请先在「订阅管理」添加订阅。")
            return

        mode = self._mode
        days = self.days_combo.currentData() or 7
        service = (self.app_svc_combo.currentData() if mode == "apps" else self.svc_combo.currentData()) or "all"
        scope = "" if service == "all" else service
        key = (mode, days, scope)
        if self._busy or (not force and key == self._loaded_key and time.monotonic() < self._next_read):
            return
        self._busy = True

        def read():
            if mode == "apps":
                return subscription_stats.app_report(days, scope, time.time())
            return subscription_stats.report(days, scope, time.time())

        def done(ok, value):
            self._busy = False
            if not ok:
                self.summary_lbl.setText("暂时无法读取统计，将自动重试。")
                self._next_read = time.monotonic() + 5
                return
            self._loaded_key = key
            self._next_read = time.monotonic() + 5
            if mode == "apps":
                self._app_rows, self._app_began = value
            else:
                self._rows, self._began = value
            self._render()

        self.owner.bridge.run(read, done)

    def _render(self):
        if self._mode == "apps":
            self._render_apps()
            return
        self.card1_title.setText("检测成功率领先")
        self.card2_title.setText("连接数最多")
        rows = list(self._rows)
        began = self._began
        order = self.order_combo.currentData() or "rate"

        stable = [dict(r, percent=round(100 * r["rate"], 1)) for r in rows if r["eligible"]]
        names = _leaders(stable, "percent") if len(stable) >= 2 else []
        headline = "、".join(names) + ("（并列）" if len(names) > 1 else "") if names else "等待可比较的样本"
        self.stable_lbl.setText(headline)
        self.stable_lbl.setToolTip(headline)

        used_names = _leaders([r for r in rows if r["connections"]], "connections")
        usage = "、".join(used_names) + ("（并列）" if len(used_names) > 1 else "") if used_names else "本期暂无新连接"
        self.used_lbl.setText(usage)
        self.used_lbl.setToolTip(usage)

        def sort_key(r):
            if order == "rate":
                return (not r["eligible"], -(r["rate"] if r["rate"] is not None else -1), -r["rounds"], r["label"])
            return (-r[order], r["label"])

        rows.sort(key=sort_key)
        self.summary_lbl.setText(f"用量统计始于 {clock(began)}" if began else "等待本地代理开始记录用量。")
        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                rate = "待检测" if row["rate"] is None else f"{row['rate']:.1%}" + ("" if row["eligible"] else " *")
                vals = (
                    row["label"],
                    rate,
                    str(row["rounds"]),
                    str(row["nodes"]),
                    str(row["days"]),
                    str(row["connections"]),
                    format_bytes(row["bytes"]),
                )
                for col, text in enumerate(vals):
                    item = QTableWidgetItem(text)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if col >= 1:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.table.setItem(i, col, item)
        finally:
            self.table.setUpdatesEnabled(True)

    def _render_apps(self):
        self.card1_title.setText("流量最高应用")
        self.card2_title.setText("本期代理总流量")
        rows = list(self._app_rows)
        began = self._app_began
        order = self.app_order_combo.currentData() or "bytes"

        total_bytes = sum(r["bytes"] for r in rows)
        total_down = sum(r["download"] for r in rows)
        total_up = sum(r["upload"] for r in rows)
        by_bytes = sorted((r for r in rows if r["bytes"] > 0), key=lambda r: (-r["bytes"], r["app"]))
        if by_bytes:
            top = by_bytes[0]
            top_text = f"{top['app']} · {format_bytes(top['bytes'])} ({top['share']:.1%})"
        else:
            top_text = "本期暂无流量记录"
        self.stable_lbl.setText(top_text)
        self.stable_lbl.setToolTip(top_text)
        total_text = (f"{format_bytes(total_bytes)} · ↓ {format_bytes(total_down)} ↑ {format_bytes(total_up)}"
                      if total_bytes > 0 else "0 B")
        self.used_lbl.setText(total_text)
        self.used_lbl.setToolTip(total_text)

        rows.sort(key=lambda r: (-r[order], -r["bytes"], r["app"]))
        self.summary_lbl.setText(f"应用流量统计始于 {clock(began)}" if began else "等待本地代理开始记录用量。")
        self.app_table.setUpdatesEnabled(False)
        try:
            self.app_table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                share = f"{row['share']:.1%}" if total_bytes > 0 else "0.0%"
                vals = (
                    row["app"],
                    format_bytes(row["bytes"]),
                    share,
                    format_bytes(row["download"]),
                    format_bytes(row["upload"]),
                    str(row["connections"]),
                )
                for col, text in enumerate(vals):
                    item = QTableWidgetItem(text)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if col >= 1:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                    self.app_table.setItem(i, col, item)
        finally:
            self.app_table.setUpdatesEnabled(True)


class SettingsPage(QWidget):
    """Two-column Clash-style grouped settings matching Linux SettingsView."""

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.syncing = False
        self._switches = []
        self._combos = []
        self._chevrons = []

        outer, layout = _scroll_page("设置")
        top_layout = QVBoxLayout(self)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(outer)

        columns = QHBoxLayout()
        columns.setSpacing(12)
        left_col = QVBoxLayout()
        left_col.setSpacing(12)
        right_col = QVBoxLayout()
        right_col.setSpacing(12)

        # Left group 1: 检测设置
        detect_card, detect_lay = self._group("检测设置")
        self.scheduled_sw = self._toggle_row(
            detect_lay, "定时检测", "scheduled", "后台按计划检测，关闭窗口后也能运行。"
        )
        self.check_switches = {
            "gemini": self._toggle_row(
                detect_lay, "Gemini 后台检测", "check_gemini",
                "关闭后跳过 Gemini 的后台复核、定时全检、异常复测与保活检查，不影响正常代理和手动检测/切线。",
            ),
            "claude": self._toggle_row(
                detect_lay, "Claude 后台检测", "check_claude",
                "关闭后跳过 Claude 的后台复核、定时全检、断连复测与保活检查，不影响正常代理和手动检测/切线。",
            ),
            "openai": self._toggle_row(
                detect_lay, "GPT / Codex 后台检测", "check_openai",
                "关闭后跳过 GPT / Codex 的后台复核、定时全检、断连复测与保活检查，不影响正常代理和手动检测/切线。",
            ),
        }
        self.follow_hint = make_label("", "muted")
        self.follow_hint.setContentsMargins(5, 0, 5, 4)
        self.follow_hint.setVisible(False)
        detect_lay.addWidget(self.follow_hint)
        self.fault_sw = self._toggle_row(
            detect_lay, "连接失败时复测", "fault_checks",
            "独立订阅检测已开启检测的 AI 代理连接失败，并复核 Antigravity 客户端报错。",
        )
        self.review_combo = self._choice_row(
            detect_lay, "独立订阅复测", "review_seconds",
            [(60, "1 分钟"), (120, "2 分钟"), (300, "5 分钟")],
            "独立订阅模式的候选复测间隔；最近 30 分钟无真实连接的服务会自动降频至 20 分钟。",
        )
        self.full_combo = self._choice_row(
            detect_lay, "全量检测间隔", "full_seconds",
            [(1800, "30 分钟"), (3600, "1 小时"), (7200, "2 小时")],
            "达到间隔后的下一次常规定时任务会全检；手动检测可随时开始。",
        )
        left_col.addWidget(detect_card)

        # Left group 2: 主备切换
        switch_card, switch_lay = self._group("主备切换")
        self.auto_core_sw = self._toggle_row(
            switch_lay, "故障时自动切换内核", "auto_core",
            "独立代理反复连接失败时，在后台验证备用内核。检测到正在传输的连接会延后接管。",
        )
        self.auto_select_sw = self._toggle_row(
            switch_lay, "自动优选", "auto_select", "允许在实测达到换线条件后切换节点。"
        )
        self.cost_combo = self._choice_row(
            switch_lay, "倍率偏好", "cost_mode",
            [
                ("prefer_low", "优先低倍率（≤ 1x）"),
                ("balanced", "不限制（速度优先）"),
                ("low_only", "尽量避免高倍率（仅应急）"),
            ],
            "自动识别节点名中的流量倍率（如 x0.1、1.5倍、x2.0，未标注按 1x 计）。优先低倍率模式在 ≤ 1x 线路健康且较快时不会为提速切向高倍率，并会从高倍率自动回切；仅在故障或慢速时用高倍率兜底。",
        )
        self.manual_combo = self._choice_row(
            switch_lay, "手动选线保护", "manual_seconds",
            [(900, "15 分钟"), (1800, "30 分钟"), (3600, "1 小时")],
            "应用于下次手动选线或识别到外部改选时；已开始的保护期按原到期时间结束。",
        )
        self._link_row(switch_lay, "选线规则", self._show_rules)
        left_col.addWidget(switch_card)
        left_col.addStretch()

        # Right group 1: 外观
        app_card, app_lay = self._group("外观")
        self.theme_seg = SegmentedControl([("light", "浅色"), ("dark", "深色"), ("system", "系统")], style="outline")
        self.theme_seg.changed.connect(lambda val: self._edit("theme", val))
        self._row(app_lay, "主题模式", self.theme_seg)
        right_col.addWidget(app_card)

        # Right group 2: 运行信息
        run_card, run_lay = self._group("运行信息")
        self.source_val = make_label("尚未添加订阅", "kicker", wrap=False)
        self._row(run_lay, "线路来源", self.source_val)
        self.target_val = make_label("gemini", "kicker", wrap=False)
        self._row(run_lay, "当前检测目标", self.target_val)
        self.autostart_sw = None
        self.auto_update_sw = None
        self.version_val = None
        self.update_btn = None
        self.update_status_lbl = None
        if platform_ops.IS_WINDOWS:
            sw = ToggleSwitch()
            sw.toggled.connect(self._toggle_autostart)
            self._switches.append(sw)
            self.autostart_sw = sw
            self._row(run_lay, "登录 Windows 时自动启动", sw)

            u_sw = ToggleSwitch()
            u_sw.toggled.connect(self._toggle_auto_update)
            self._switches.append(u_sw)
            self.auto_update_sw = u_sw
            self._row(
                run_lay,
                "启动时自动检查更新",
                u_sw,
                "每 6 小时在后台检查一次 GitHub 新版本（优先走本地代理），发现新版本时自动弹窗提醒一次。",
            )

            self.version_val = make_label(f"v{win_updater.current_version()}", "kicker", wrap=False)
            self._row(run_lay, "当前版本", self.version_val)

            upd_box = QWidget()
            upd_lay = QHBoxLayout(upd_box)
            upd_lay.setContentsMargins(0, 0, 0, 0)
            upd_lay.setSpacing(8)
            self.update_status_lbl = make_label("", "kicker", wrap=False)
            self.update_status_lbl.setTextFormat(Qt.TextFormat.RichText)
            self.update_btn = QPushButton("检查更新")
            self.update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.update_btn.clicked.connect(self._check_updates)
            upd_lay.addWidget(self.update_status_lbl)
            upd_lay.addWidget(self.update_btn)
            self._row(run_lay, "软件更新", upd_box)
        self._link_row(run_lay, "最近检测与换线", self._show_decision)
        self._link_row(run_lay, "打开使用说明", self._open_guide)
        right_col.addWidget(run_card)
        right_col.addStretch()

        columns.addLayout(left_col, 1)
        columns.addLayout(right_col, 1)
        layout.addLayout(columns)
        layout.addStretch()

    def _group(self, title):
        card, lay = make_card((12, 8, 12, 10), 2, role="settingsGroup")
        heading = make_label(title, "settingsHeading", wrap=False)
        heading.setContentsMargins(4, 6, 4, 6)
        lay.addWidget(heading)
        return card, lay

    def _row(self, parent_lay, title, widget, tip=None):
        row_w = QWidget()
        row_w.setMinimumHeight(38)
        r_lay = QHBoxLayout(row_w)
        r_lay.setContentsMargins(5, 4, 5, 4)
        r_lay.setSpacing(10)
        lbl = make_label(title, wrap=False)
        r_lay.addWidget(lbl)
        r_lay.addStretch()
        r_lay.addWidget(widget)
        if tip:
            row_w.setToolTip(tip)
        parent_lay.addWidget(row_w)
        return row_w

    def _toggle_row(self, parent_lay, title, key, tip):
        sw = ToggleSwitch()
        sw.toggled.connect(lambda v: self._edit(key, v))
        self._switches.append(sw)
        self._row(parent_lay, title, sw, tip)
        return sw

    def _choice_row(self, parent_lay, title, key, items, tip):
        combo = FerryComboBox()
        for val, lbl in items:
            combo.addItem(lbl, val)
        combo.currentIndexChanged.connect(lambda: self._edit(key, combo.currentData()))
        self._combos.append(combo)
        self._row(parent_lay, title, combo, tip)
        return combo

    def _link_row(self, parent_lay, title, callback):
        btn = QPushButton()
        btn.setProperty("role", "settingsLink")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setMinimumHeight(36)
        b_lay = QHBoxLayout(btn)
        b_lay.setContentsMargins(6, 4, 6, 4)
        b_lay.addWidget(make_label(title, wrap=False))
        b_lay.addStretch()
        chev = QLabel()
        chev.setFixedSize(14, 14)
        self._chevrons.append(chev)
        b_lay.addWidget(chev)
        btn.clicked.connect(callback)
        parent_lay.addWidget(btn)
        return btn

    def apply_theme(self, mode):
        pal = qt_theme.palette(mode)
        for sw in self._switches:
            sw.set_theme_mode(mode)
        for combo in self._combos:
            combo.set_theme_mode(mode)
        pix = glyph_pixmap("chevron_right", pal["secondary"], 14)
        for chev in self._chevrons:
            chev.setPixmap(pix)

    def _edit(self, key, value):
        if not self.syncing and value is not None:
            self.owner.apply_setting(key, value)

    def _toggle_autostart(self, enabled):
        if not self.syncing:
            try:
                platform_ops.set_autostart(enabled)
            except OSError:
                pass

    def _toggle_auto_update(self, enabled):
        if not self.syncing:
            try:
                win_updater.set_auto_check_enabled(enabled)
            except OSError:
                pass

    def _check_updates(self):
        if hasattr(self.owner, "open_available_update"):
            self.owner.open_available_update()
        elif getattr(self.owner, "available_update", None) and hasattr(self.owner, "open_update_dialog"):
            self.owner.open_update_dialog(allow_skip=True)
        elif hasattr(self.owner, "check_updates"):
            self.owner.check_updates(manual=True)

    def set_update_state(self, text="", busy=False, has_update=False):
        if self.update_status_lbl is not None:
            if has_update and text:
                self.update_status_lbl.setText(
                    f"<span style='color:#e53935;font-size:11px;'>●</span>&nbsp;{html.escape(text)}"
                )
            else:
                self.update_status_lbl.setText(html.escape(text) if text else "")
        if self.update_btn is not None:
            self.update_btn.setEnabled(not busy)
            if busy:
                self.update_btn.setText("正在检查…")
                set_prop(self.update_btn, "role", "")
            elif has_update:
                self.update_btn.setText("立即更新")
                set_prop(self.update_btn, "role", "primary")
            else:
                self.update_btn.setText("检查更新")
                set_prop(self.update_btn, "role", "")

    def _show_rules(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("选线规则")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)
        rules = (
            ("线路达标", "最近连续三轮双端成功，近期成功率至少为 80%，两个入口的 P90 耗时均不超过 5 秒，且入口没有连续高重传。"),
            ("主线与备线", "每个 AI 服务按自己的主线出口地区优先复核备线。主线连续两轮失败、连续高重传，或同地区有持续明显更快（综合评分改善至少 20% 且 0.20 秒）的达标线路时自动切换。"),
            ("流量倍率偏好", "自动从节点名解析流量倍率（如 x0.1、1.5倍、x2.0，未标注按 1x 计）。默认「优先低倍率」在 ≤ 1x 线路健康且 P90 ≤ 2.5 秒时不会为提速切向高倍率，且会从高倍率自动回切到低倍率，但保留高倍率作为断线或慢速兜底。"),
            ("故障与慢速接管", "当前线路断线、不达标或 P90 超过 2.5 秒时，也会跨地区切换到更快的可用线路。手动选线仅在表现良好时保留；需要完全锁死节点时可关闭「自动优选」。"),
        )
        for idx, (title, body) in enumerate(rules):
            if idx:
                lay.addWidget(make_divider())
            lay.addWidget(make_label(title, "sectionTitle"))
            txt = make_label(body)
            txt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            lay.addWidget(txt)
        ok = QPushButton("关闭")
        ok.clicked.connect(dlg.accept)
        lay.addWidget(ok, alignment=Qt.AlignmentFlag.AlignRight)
        dlg.resize(520, 320)
        dlg.exec()

    def _show_decision(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("最近检测与换线")
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        preset = storage.get_preset()
        reports = {key: storage.read_report(key) for key in PRESETS}
        report = reports.get(preset, {})

        head = QHBoxLayout()
        head.addWidget(make_label(f"{PRESETS[preset].title} · 最近检测", "sectionTitle"))
        head.addStretch()
        head.addWidget(make_label(clock(report.get("checked")), "kicker"))
        lay.addLayout(head)
        lay.addWidget(make_label(report.get("reason") or "尚无检测记录"))

        changes = [(PRESETS[key].title, rep["last_change"]) for key, rep in reports.items() if rep.get("last_change")]
        if not changes:
            lay.addWidget(make_divider())
            lay.addWidget(make_label("尚无换线记录", "muted"))
        else:
            for title, change in sorted(changes, key=lambda e: e[1].get("ts") or 0, reverse=True):
                lay.addWidget(make_divider())
                ch_head = QHBoxLayout()
                ch_head.addWidget(make_label(f"{title} · 最近换线", "sectionTitle"))
                ch_head.addStretch()
                stamp = clock(change.get("ts")) + (f" · {change['by']}" if change.get("by") else "")
                ch_head.addWidget(make_label(stamp, "kicker"))
                lay.addLayout(ch_head)
                grid = QGridLayout()
                grid.setHorizontalSpacing(14)
                grid.setVerticalSpacing(4)
                fields = [("原线路", change.get("old") or "—"), ("新线路", change.get("new") or "—")]
                reason, _, region = (change.get("reason") or "").partition(" · 出口地区 ")
                if reason:
                    fields.append(("原因", reason))
                if region:
                    fields.append(("出口地区", region))
                for r_idx, (k, v) in enumerate(fields):
                    grid.addWidget(make_label(k, "kicker", wrap=False), r_idx, 0)
                    val = make_label(v)
                    val.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                    grid.addWidget(val, r_idx, 1)
                grid.setColumnStretch(1, 1)
                lay.addLayout(grid)

        ok = QPushButton("关闭")
        ok.clicked.connect(dlg.accept)
        lay.addWidget(ok, alignment=Qt.AlignmentFlag.AlignRight)
        dlg.resize(520, 340)
        dlg.exec()

    def _open_guide(self):
        guide = platform_ops.resource_dir() / "使用说明.md"
        if guide.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(guide)))

    def refresh(self):
        self.syncing = True
        try:
            prefs = storage.preferences()
            scheduled = storage.scheduled_enabled()
            automatic = not storage.paused()
            self.scheduled_sw.setChecked(scheduled)
            for service, sw in self.check_switches.items():
                sw.setChecked(storage.service_check_enabled(service, prefs))
                sw.setEnabled(scheduled)
            follow_hint = ""
            if scheduled and subscription.enabled():
                follow = subscription.general_follow()
                if not storage.service_check_enabled(follow, prefs):
                    labels = {"gemini": "Gemini", "claude": "Claude", "openai": "GPT / Codex"}
                    follow_hint = f"提示：当前普通网页流量正跟随 {labels.get(follow, follow)}，关闭后仍正常代理但不再自动换线。"
            self.follow_hint.setText(follow_hint)
            self.follow_hint.setVisible(bool(follow_hint))
            self.fault_sw.setChecked(prefs["fault_checks"])
            self.fault_sw.setEnabled(scheduled)
            self.auto_select_sw.setChecked(automatic)
            self.auto_core_sw.setChecked(prefs["auto_core"])
            self.auto_core_sw.setEnabled(scheduled and automatic)
            for combo, key in (
                (self.review_combo, "review_seconds"),
                (self.full_combo, "full_seconds"),
                (self.cost_combo, "cost_mode"),
                (self.manual_combo, "manual_seconds"),
            ):
                idx = combo.findData(prefs[key])
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            self.theme_seg.set_value(prefs["theme"])
            source_text = (
                "独立订阅" if subscription.enabled()
                else ("Clash 兼容模式" if route_tool.control.verge_configured() else "尚未添加订阅")
            )
            self.source_val.setText(source_text)
            preset = storage.get_preset()
            self.target_val.setText(PRESETS[preset].title if preset in PRESETS else preset)
            if self.autostart_sw is not None:
                self.autostart_sw.setChecked(platform_ops.autostart_enabled())
            if self.auto_update_sw is not None:
                self.auto_update_sw.setChecked(win_updater.auto_check_enabled())
            if self.version_val is not None:
                self.version_val.setText(f"v{win_updater.current_version()}")
        finally:
            self.syncing = False


def _render_release_notes_html(text, pal):
    """Convert GitHub Release Markdown into clean, theme-aware HTML for QTextBrowser."""
    code_bg = pal.get("inset", "#f1f2f5")
    code_ink = pal.get("ink", "#1d1d1f")
    link_ink = pal.get("blue", "#005bc2")
    muted_ink = pal.get("muted", "#555963")

    def fmt_inline(raw):
        tokens = []

        def stash(snippet):
            tokens.append(snippet)
            return f"\x00T{len(tokens) - 1}\x00"

        escaped = html.escape(raw)
        escaped = re.sub(
            r"`([^`]+)`",
            lambda m: stash(
                f"<span style='background-color:{code_bg};color:{code_ink};"
                f"font-family:Consolas,\"Cascadia Mono\",monospace;font-size:12px;'>"
                f"&nbsp;{m.group(1)}&nbsp;</span>"
            ),
            escaped,
        )
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
            lambda m: stash(f"<a href='{m.group(2)}' style='color:{link_ink};text-decoration:none;'>{m.group(1)}</a>"),
            escaped,
        )
        escaped = re.sub(
            r"(https?://[^\s<>]+)",
            lambda m: stash(f"<a href='{m.group(1)}' style='color:{link_ink};text-decoration:none;'>{m.group(1)}</a>"),
            escaped,
        )
        escaped = re.sub(r"\*\*(.+?)\*\*", lambda m: f"<b>{m.group(1).strip()}</b>", escaped)
        for idx, snippet in enumerate(tokens):
            escaped = escaped.replace(f"\x00T{idx}\x00", snippet)
        return escaped

    lines = (text or "").replace("\r\n", "\n").splitlines()
    blocks = []
    in_list = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if in_list:
                blocks.append("</ul>")
                in_list = False
            continue
        heading = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        bullet = re.match(r"^[-*•]\s+(.+)$", stripped)
        if heading:
            if in_list:
                blocks.append("</ul>")
                in_list = False
            blocks.append(
                f"<p style='margin:10px 0 6px 0;font-size:14px;font-weight:700;color:{code_ink};'>"
                f"{fmt_inline(heading.group(2))}</p>"
            )
        elif bullet:
            if not in_list:
                blocks.append("<ul style='margin:6px 0 8px 0;padding-left:18px;'>")
                in_list = True
            blocks.append(f"<li style='margin:4px 0;line-height:155%;'>{fmt_inline(bullet.group(1))}</li>")
        else:
            if in_list:
                blocks.append("</ul>")
                in_list = False
            style = f"color:{muted_ink};font-size:12.5px;" if stripped.startswith("**Full Changelog**") else ""
            blocks.append(f"<p style='margin:5px 0;line-height:155%;{style}'>{fmt_inline(stripped)}</p>")
    if in_list:
        blocks.append("</ul>")
    body = "".join(blocks) or f"<p style='color:{muted_ink};'>该版本未附带更新说明，可前往 GitHub Release 页面查看详情。</p>"
    return (
        f"<div style='font-family:\"Segoe UI\",\"Microsoft YaHei UI\",sans-serif;"
        f"font-size:13px;color:{code_ink};line-height:155%;'>{body}</div>"
    )


class UpdateDialog(QDialog):
    """Modal dialog for reviewing release notes and running SHA-256 verified Windows updates."""

    _progress = Signal(str, int, int)
    _finished = Signal(bool, object)

    def __init__(self, owner, info, allow_skip=False):
        super().__init__(owner)
        self.owner = owner
        self.info = info
        self._downloading = False
        self._cancel = threading.Event()
        theme_mode = getattr(owner, "theme_mode", "system")
        pal = qt_theme.palette(theme_mode)

        self.setWindowTitle(f"发现新版本 v{info['latest']}")
        self.resize(600, 480)
        self.setMinimumSize(520, 380)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(14)

        # Clean app header: icon + title + version chip
        head = QHBoxLayout()
        head.setSpacing(14)
        logo = QLabel()
        logo.setPixmap(app_pixmap(44))
        logo.setFixedSize(44, 44)
        head.addWidget(logo, 0, Qt.AlignmentFlag.AlignTop)

        title_col = QVBoxLayout()
        title_col.setSpacing(6)
        title_lbl = make_label(f"Ferry v{info['latest']} 已发布", "heroTitle", wrap=False)
        title_col.addWidget(title_lbl)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(8)
        ver_chip = make_label(f"v{info['current']}  →  v{info['latest']}", "chip", wrap=False)
        set_prop(ver_chip, "state", "good")
        meta_row.addWidget(ver_chip)
        size_mb = f"安装包约 {info['setup_size'] / (1024 * 1024):.1f} MB" if info.get("setup_size") else "Windows 安装包"
        meta_row.addWidget(make_label(f"{size_mb} · SHA-256 校验", "kicker", wrap=False))
        meta_row.addStretch()
        title_col.addLayout(meta_row)
        head.addLayout(title_col, 1)
        lay.addLayout(head)

        # Styled Markdown release notes card (no raw **/`/` or harsh focus underline)
        notes_card, notes_lay = make_card((14, 12, 14, 12), 0, role="card")
        notes = QTextBrowser()
        notes.setReadOnly(True)
        notes.setOpenExternalLinks(True)
        notes.setFrameShape(QFrame.Shape.NoFrame)
        notes.setStyleSheet("QTextBrowser { background: transparent; border: none; padding: 0px; }")
        notes.setHtml(_render_release_notes_html(info.get("notes") or "", pal))
        notes_lay.addWidget(notes, 1)
        lay.addWidget(notes_card, 1)

        self.status_lbl = make_label("", "kicker")
        self.status_lbl.setVisible(False)
        lay.addWidget(self.status_lbl)

        self.bar = QProgressBar()
        self.bar.setProperty("role", "quota")
        self.bar.setTextVisible(False)
        self.bar.setVisible(False)
        lay.addWidget(self.bar)

        lay.addWidget(make_divider())

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.skip_btn = QPushButton("跳过此版本")
        self.skip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip_btn.clicked.connect(self._skip_version)
        self.skip_btn.setVisible(bool(allow_skip))
        btn_row.addWidget(self.skip_btn)

        self.web_btn = QPushButton("前往 Release 页面")
        self.web_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.web_btn.clicked.connect(self._open_release)
        btn_row.addWidget(self.web_btn)
        btn_row.addStretch()

        self.close_btn = QPushButton("稍后")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self._cancel_or_close)
        btn_row.addWidget(self.close_btn)

        can_auto = bool(info.get("setup_url") and info.get("checksum_url"))
        label = "下载并安装" if info.get("installed") else "下载新版安装程序"
        self.install_btn = QPushButton(label)
        self.install_btn.setProperty("role", "primary")
        self.install_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.install_btn.setVisible(can_auto)
        self.install_btn.clicked.connect(self._start_download)
        btn_row.addWidget(self.install_btn)
        lay.addLayout(btn_row)

        self._progress.connect(self._on_progress)
        self._finished.connect(self._on_finished)

    def _open_release(self):
        QDesktopServices.openUrl(QUrl(self.info.get("url") or win_updater.RELEASES_URL))

    def _skip_version(self):
        try:
            win_updater.set_skipped_version(self.info["latest"])
        except OSError:
            pass
        self.reject()

    def _cancel_or_close(self):
        if self._downloading:
            self._cancel.set()
            self.status_lbl.setText("正在取消下载…")
            self.close_btn.setEnabled(False)
            return
        self.reject()

    def closeEvent(self, event):
        if self._downloading:
            self._cancel.set()
        super().closeEvent(event)

    def _start_download(self):
        if self._downloading:
            return
        self._downloading = True
        self._cancel.clear()
        self.install_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.close_btn.setText("取消下载")
        self.status_lbl.setText("正在准备下载更新…")
        self.status_lbl.setVisible(True)
        self.bar.setRange(0, 0)
        self.bar.setVisible(True)

        def worker():
            try:
                path = win_updater.download_and_verify(
                    self.info,
                    on_progress=lambda stage, done, total: self._progress.emit(stage, done, total),
                    cancel_event=self._cancel,
                )
            except Exception as err:
                self._finished.emit(False, err)
            else:
                self._finished.emit(True, path)

        threading.Thread(target=worker, name="ferry-updater-download", daemon=True).start()

    def _on_progress(self, stage, done, total):
        if total > 0:
            self.bar.setRange(0, 1000)
            self.bar.setValue(min(1000, int(done * 1000 / total)))
            self.status_lbl.setText(f"{stage} {done / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB")
        else:
            self.bar.setRange(0, 0)
            self.status_lbl.setText(stage)

    def _on_finished(self, ok, value):
        self._downloading = False
        self.close_btn.setEnabled(True)
        self.close_btn.setText("关闭")
        if not ok:
            self.install_btn.setEnabled(True)
            self.skip_btn.setEnabled(True)
            self.bar.setVisible(False)
            if isinstance(value, win_updater.UpdateCancelled):
                self.status_lbl.setText("已取消下载。")
            else:
                self.status_lbl.setText(str(value) or "更新下载失败，可前往 Release 页面手动下载。")
            return
        self.status_lbl.setText("SHA-256 校验通过，正在启动安装程序…")
        try:
            win_updater.launch_installer(value, silent=bool(self.info.get("installed")))
        except Exception as err:
            self.install_btn.setEnabled(True)
            self.status_lbl.setText(f"启动安装程序失败：{err}")
            return
        self.accept()
        if hasattr(self.owner, "exit_for_update"):
            self.owner.exit_for_update()
