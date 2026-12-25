"""PySide6 (Qt6) desktop window and system tray for Ferry, faithful to Linux GTK design."""
import sys
import time

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

import platform_ops
import power
import qt_theme
from qt_views import (
    ClaudeDetailPage,
    ConnectionsPage,
    HomePage,
    ProxyPage,
    ServicePage,
    SettingsPage,
    SourcesPage,
    StatsPage,
    UpdateDialog,
)
from qt_widgets import (
    APP_NAME,
    AsyncBridge,
    app_icon,
    app_pixmap,
    brand_icon,
    glyph_icon,
    make_divider,
    make_label,
)
import route_tool
import storage
import subscription
from targets import PRESETS
import win_updater


class FerryMainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1120, 740)
        self.setMinimumSize(680, 480)

        self.bridge = AsyncBridge(self)
        self.theme_mode = storage.preferences().get("theme", "system")
        self.power_state = "stopped"
        self.power_busy = False
        self.quit_requested = False
        self.active_nav = "home"
        self.retest_busy = False
        self.update_busy = False
        self.available_update = None
        self.pending_update_prompt = None
        self._update_dialog_open = False
        self.pending_target = None
        self.submitting_scans = set()

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header bar matching Linux GTK HeaderBar
        header = QWidget()
        header.setObjectName("FerryHeader")
        header.setFixedHeight(50)
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(14, 0, 14, 0)
        h_lay.setSpacing(8)

        self.brand_box = QWidget()
        b_lay = QHBoxLayout(self.brand_box)
        b_lay.setContentsMargins(0, 0, 0, 0)
        b_lay.setSpacing(8)
        logo_img = QLabel()
        logo_img.setPixmap(app_pixmap(30))
        logo_img.setFixedSize(30, 30)
        b_lay.addWidget(logo_img)
        b_lay.addWidget(make_label(APP_NAME, "brand", wrap=False))
        h_lay.addWidget(self.brand_box)

        self.back_btn = QPushButton("返回线路列表")
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.setToolTip("返回线路列表（Esc）")
        self.back_btn.clicked.connect(self.back_from_detail)
        self.back_btn.setVisible(False)
        h_lay.addWidget(self.back_btn)

        h_lay.addStretch()

        self.check_btn = QPushButton("开始检测")
        self.check_btn.setProperty("role", "primary")
        self.check_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.check_btn.setIconSize(QSize(14, 14))
        self.check_btn.clicked.connect(self.start_check)
        self.check_btn.setVisible(False)
        h_lay.addWidget(self.check_btn)

        self.retest_btn = QPushButton("重新检测")
        self.retest_btn.setProperty("role", "primary")
        self.retest_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retest_btn.setIconSize(QSize(14, 14))
        self.retest_btn.clicked.connect(self.retest_claude_detail)
        self.retest_btn.setVisible(False)
        h_lay.addWidget(self.retest_btn)

        self.power_btn = QPushButton("启动代理")
        self.power_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.power_btn.setIconSize(QSize(15, 15))
        self.power_btn.clicked.connect(self.toggle_power)
        h_lay.addWidget(self.power_btn)
        root.addWidget(header)

        # Body: sidebar + stacked pages
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.sidebar = QWidget()
        self.sidebar.setObjectName("FerrySidebar")
        self.sidebar.setFixedWidth(176)
        s_lay = QVBoxLayout(self.sidebar)
        s_lay.setContentsMargins(12, 14, 12, 12)
        s_lay.setSpacing(4)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons = {}
        self.nav_glyphs = {}

        def add_section(name):
            cap = make_label(name, "navCaption", wrap=False)
            cap.setContentsMargins(6, 10, 4, 4)
            s_lay.addWidget(cap)

        def add_nav(key, text, glyph=None, icon=None, icon_size=18):
            btn = QPushButton("  " + text)
            btn.setProperty("role", "nav")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setIconSize(QSize(icon_size, icon_size))
            if icon is not None:
                btn.setIcon(icon)
            if glyph is not None:
                self.nav_glyphs[key] = glyph
            btn.clicked.connect(lambda _=False, k=key: self.navigate(k))
            self.nav_group.addButton(btn)
            self.nav_buttons[key] = btn
            s_lay.addWidget(btn)

        add_nav("home", "首页", glyph="home", icon_size=18)
        add_section("AI 服务")
        for key, spec in PRESETS.items():
            add_nav(f"service:{key}", spec.title, icon=brand_icon(spec.title, 25), icon_size=25)
        s_lay.addSpacing(8)
        s_lay.addWidget(make_divider("sidebarDivider"))
        add_section("工作区")
        add_nav("sources", "订阅管理", glyph="sources", icon_size=18)
        add_nav("stats", "订阅统计", glyph="stats", icon_size=18)
        add_nav("proxy", "本地代理", glyph="proxy", icon_size=18)
        add_nav("connections", "最近连接", glyph="connections", icon_size=18)
        add_nav("settings", "设置", glyph="settings", icon_size=18)
        s_lay.addStretch()
        self.rail_mode = make_label("尚未添加订阅", "kicker", wrap=False)
        self.rail_mode.setContentsMargins(6, 4, 4, 2)
        s_lay.addWidget(self.rail_mode)
        body.addWidget(self.sidebar)

        self.stack = QStackedWidget()
        self.home_page = HomePage(self)
        self.service_page = ServicePage(self)
        self.detail_page = ClaudeDetailPage(self)
        self.sources_page = SourcesPage(self)
        self.proxy_page = ProxyPage(self)
        self.connections_page = ConnectionsPage(self)
        self.stats_page = StatsPage(self)
        self.settings_page = SettingsPage(self)

        self.pages = {
            "home": self.home_page,
            "service": self.service_page,
            "details": self.detail_page,
            "sources": self.sources_page,
            "proxy": self.proxy_page,
            "connections": self.connections_page,
            "stats": self.stats_page,
            "settings": self.settings_page,
        }
        for page in self.pages.values():
            self.stack.addWidget(page)
        body.addWidget(self.stack, 1)
        root.addLayout(body, 1)

        self._setup_tray()
        self.apply_theme(self.theme_mode)
        self.navigate("home")

        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self._on_timer)
        self.timer.start()

        # On Windows, resume the local proxy automatically if it was left enabled.
        if platform_ops.IS_WINDOWS and subscription.enabled() and not subscription.stopped():
            self.change_power(True)
        else:
            self.refresh_all()

        self.update_timer = QTimer(self)
        self.update_timer.setSingleShot(True)
        self.update_timer.setInterval(8000)
        self.update_timer.timeout.connect(self._auto_check_updates)
        self.update_poll_timer = QTimer(self)
        self.update_poll_timer.setInterval(1800 * 1000)
        self.update_poll_timer.timeout.connect(self._auto_check_updates)
        if platform_ops.IS_WINDOWS:
            if win_updater.should_auto_check():
                self.update_timer.start()
            self.update_poll_timer.start()

    def _setup_tray(self):
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(app_icon(), self)
        tray.setToolTip(APP_NAME)
        menu = QMenu(self)
        self.tray_menu = menu
        open_act = QAction("打开 Ferry", self)
        open_act.triggered.connect(self.present_window)
        self.tray_power_act = QAction("启动代理", self)
        self.tray_power_act.triggered.connect(self.toggle_power)
        self.tray_update_act = QAction("", self)
        self.tray_update_act.setVisible(False)
        self.tray_update_act.triggered.connect(self._tray_open_update)
        quit_act = QAction("退出 Ferry", self)
        quit_act.triggered.connect(self.quit_ferry)
        menu.addAction(open_act)
        menu.addAction(self.tray_power_act)
        menu.addAction(self.tray_update_act)
        menu.addSeparator()
        menu.addAction(quit_act)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        tray.show()
        self.tray = tray

    def _tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.present_window()

    def present_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.refresh_all()
        if self.pending_update_prompt and not self._update_dialog_open:
            QTimer.singleShot(150, self._maybe_prompt_pending_update)

    def _tray_open_update(self):
        self.present_window()
        self.navigate("settings")
        self.open_available_update()

    def _refresh_icons(self):
        pal = qt_theme.palette(self.theme_mode)
        has_update = bool(self.available_update)
        for key, glyph in self.nav_glyphs.items():
            btn = self.nav_buttons[key]
            color = pal["sel_ink"] if btn.isChecked() else pal["ink"]
            btn.setIcon(glyph_icon(glyph, color, 18, badge=(key == "settings" and has_update)))
        self.power_btn.setIcon(glyph_icon("power", pal["blue"], 15))
        self.back_btn.setIcon(glyph_icon("back", pal["blue"], 15))
        self.check_btn.setIcon(glyph_icon("play", "#ffffff", 13))
        self.retest_btn.setIcon(glyph_icon("refresh", "#ffffff", 14))

    def apply_theme(self, mode):
        self.theme_mode = mode
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qt_theme.stylesheet(mode))
        self._refresh_icons()
        self.service_page.apply_theme(mode)
        self.sources_page.apply_theme(mode)
        self.proxy_page.apply_theme(mode)
        self.stats_page.apply_theme(mode)
        self.settings_page.apply_theme(mode)

    def _set_header_mode(self, page_kind):
        is_detail = page_kind == "details"
        is_service = page_kind == "service"
        self.brand_box.setVisible(not is_detail)
        self.back_btn.setVisible(is_detail)
        self.check_btn.setVisible(is_service)
        self.retest_btn.setVisible(is_detail)

    def navigate(self, target):
        self.active_nav = target
        if target.startswith("service:"):
            preset = target.split(":", 1)[1]
            self.nav_buttons[target].setChecked(True)
            self.pending_target = preset
            self._sync_pending_target()
            self.service_page.set_preset(preset)
            self.stack.setCurrentWidget(self.service_page)
            self._set_header_mode("service")
        else:
            if target in self.nav_buttons:
                self.nav_buttons[target].setChecked(True)
            self.stack.setCurrentWidget(self.pages[target])
            self._set_header_mode(target)
        self._refresh_icons()
        self.refresh_all()

    def _sync_pending_target(self):
        if self.pending_target is None:
            return
        try:
            storage.select_preset(self.pending_target, wait=False)
        except BlockingIOError:
            return
        except (OSError, ValueError):
            pass
        self.pending_target = None

    def open_service(self, preset):
        self.navigate(f"service:{preset}")

    def open_claude_detail(self, node=None):
        self.detail_page.node = node
        self.detail_page.scope_seg.set_value("route")
        self.detail_page.scope = "route"
        self.stack.setCurrentWidget(self.detail_page)
        self._set_header_mode("details")
        self.detail_page.refresh(node)

    def back_from_detail(self):
        self.navigate("service:claude")

    def retest_claude_detail(self):
        if self.retest_busy:
            return
        self.retest_busy = True
        self.retest_btn.setEnabled(False)
        self.retest_btn.setText("正在提交…")
        node = self.detail_page.node

        def run():
            route_tool.request_claude_checks(node)

        def done(ok, err):
            self.retest_busy = False
            self.retest_btn.setText("重新检测")
            self.retest_btn.setEnabled(True)
            if not ok:
                QMessageBox.warning(self, "环境检测未提交", str(err))
            self.refresh_all()

        self.bridge.run(run, done)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.stack.currentWidget() is self.detail_page:
            self.back_from_detail()
            return
        super().keyPressEvent(event)

    def apply_setting(self, key, value):
        try:
            if key == "scheduled":
                route_tool.set_scheduled(value)
            elif key == "auto_select":
                storage.set_paused(not value)
            else:
                storage.set_preference(key, value)
                if key == "theme":
                    self.apply_theme(value)
        except Exception as err:
            QMessageBox.warning(self, "设置未保存", str(err))
        self.refresh_all()

    def start_check(self):
        if not subscription.enabled() and not route_tool.control.verge_configured():
            self.navigate("sources")
            return
        preset = self.service_page.preset if self.stack.currentWidget() is self.service_page else storage.get_preset()
        if preset in self.submitting_scans:
            return
        self.submitting_scans.add(preset)
        self._render_check_button()

        def run():
            if storage.get_preset() != preset:
                try:
                    storage.select_preset(preset, wait=True)
                except (OSError, ValueError):
                    pass
            route_tool.request_full(preset)

        def done(ok, err):
            self.submitting_scans.discard(preset)
            if not ok:
                QMessageBox.warning(self, "未能开始检测", str(err))
            self.refresh_all()

        self.bridge.run(run, done)

    def _render_check_button(self):
        preset = self.service_page.preset if self.stack.currentWidget() is self.service_page else storage.get_preset()
        job = storage.progress()
        job_preset = job.get("preset", "gemini") if job else None
        running = bool(job) and job_preset == preset
        full_scan = running and job.get("full_scan", job.get("phase") == "全量检测")
        pending = route_tool.request_pending(preset)
        submitting = preset in self.submitting_scans
        if submitting:
            text = "正在提交…"
        elif pending:
            text = "全检已排队"
        elif full_scan:
            text = "全检进行中"
        else:
            text = "开始全检" if job else "开始检测"
        self.check_btn.setText(text)
        can_run = (
            not subscription.stopped()
            and bool(power.managed_unit())
            and not (pending or submitting or full_scan)
        )
        self.check_btn.setEnabled(can_run)

    def _render_power(self):
        labels = {
            "starting": "正在启动…",
            "stopping": "正在停止…",
            "running": "停止代理",
            "stopped": "启动代理",
            "failed": "重试启动代理",
            "restarting": "重试启动代理",
            "unknown": "重查代理状态",
        }
        text = labels.get(self.power_state, "启动代理")
        sensitive = not self.power_busy and self.power_state not in ("starting", "stopping")
        self.power_btn.setText(text)
        self.power_btn.setEnabled(sensitive)
        if self.tray is not None:
            self.tray_power_act.setText(text)
            self.tray_power_act.setEnabled(sensitive)
            if self.power_state == "running":
                tip = f"{APP_NAME} · 运行中 (127.0.0.1:{subscription.proxy_port()})"
            elif self.power_state in ("starting", "stopping"):
                tip = f"{APP_NAME} · {text}"
            else:
                tip = f"{APP_NAME} · 已停止"
            self.tray.setToolTip(tip)

    def toggle_power(self):
        if self.power_busy:
            return
        if not power.managed_unit():
            self.present_window()
            self.navigate("sources")
            self.sources_page.feedback.setText("请先添加一份订阅，再点「启动代理」。")
            return
        self.change_power(self.power_state != "running")

    def change_power(self, start):
        self.power_busy = True
        self.power_state = "starting" if start else "stopping"
        self._render_power()

        def run():
            power.set_running(start)

        def done(ok, err):
            self.power_busy = False
            unit = power.managed_unit()
            self.power_state = power.runtime_state(unit) if unit else "stopped"
            self._render_power()
            self.refresh_all()
            if not ok:
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Critical)
                box.setWindowTitle("代理启动未完成" if start else "代理停止未完成")
                detail = str(err).strip() if err else ""
                box.setText(detail or "请检查后台代理状态并重试。")
                retry = box.addButton("重试", QMessageBox.ButtonRole.AcceptRole)
                box.addButton("强制退出" if self.quit_requested else "关闭", QMessageBox.ButtonRole.RejectRole)
                box.exec()
                if box.clickedButton() is retry:
                    self.change_power(start)
                elif self.quit_requested:
                    if platform_ops.IS_WINDOWS:
                        import win_supervisor
                        win_supervisor.get_supervisor().shutdown()
                    QApplication.quit()
                else:
                    self.quit_requested = False
                return
            if self.quit_requested:
                if start:
                    self.change_power(False)
                else:
                    if platform_ops.IS_WINDOWS:
                        import win_supervisor
                        win_supervisor.get_supervisor().shutdown()
                    QApplication.quit()

        self.bridge.run(run, done)

    def _sync_update_badge(self):
        info = self.available_update
        self._refresh_icons()
        if info:
            self.settings_page.set_update_state(f"发现新版本 v{info['latest']}", busy=False, has_update=True)
            if self.tray is not None and hasattr(self, "tray_update_act"):
                self.tray_update_act.setText(f"● 发现新版本 v{info['latest']}")
                self.tray_update_act.setVisible(True)
        else:
            if self.tray is not None and hasattr(self, "tray_update_act"):
                self.tray_update_act.setVisible(False)

    def _maybe_prompt_pending_update(self):
        info = self.pending_update_prompt
        if not info or self._update_dialog_open or not self.isVisible() or self.isMinimized():
            return
        self.pending_update_prompt = None
        if win_updater.should_prompt_version(info.get("latest")):
            win_updater.set_prompted_version(info["latest"])
            self.open_update_dialog(info, allow_skip=True)

    def _maybe_prompt_update(self, info):
        if not info or not win_updater.should_prompt_version(info.get("latest")):
            return
        if self.isVisible() and not self.isMinimized() and not self._update_dialog_open:
            self.pending_update_prompt = None
            win_updater.set_prompted_version(info["latest"])
            self.open_update_dialog(info, allow_skip=True)
        else:
            self.pending_update_prompt = info
            if self.tray is not None and self.tray.supportsMessages():
                self.tray.showMessage(
                    "Ferry 发现新版本",
                    f"v{info['latest']} 已发布，打开窗口或点击托盘菜单即可升级。",
                    QSystemTrayIcon.MessageIcon.Information,
                    6000,
                )

    def open_available_update(self):
        info = self.available_update
        if info:
            age = time.time() - float(info.get("checked_at") or 0)
            if platform_ops.IS_WINDOWS and age >= win_updater.CACHE_FRESH_SECONDS and not self.update_busy:
                self.check_updates(manual=True, fallback_info=info, allow_skip_on_manual=True)
                return
            self.pending_update_prompt = None
            if info.get("latest"):
                win_updater.set_prompted_version(info["latest"])
            self.open_update_dialog(info, allow_skip=True)
        else:
            self.check_updates(manual=True)

    def open_update_dialog(self, info=None, allow_skip=True):
        target = info or self.available_update
        if not target or self._update_dialog_open:
            return
        self._update_dialog_open = True
        try:
            dlg = UpdateDialog(self, target, allow_skip=allow_skip)
            dlg.exec()
        finally:
            self._update_dialog_open = False
        if win_updater.skipped_version() == target.get("latest"):
            self.available_update = None
            self.pending_update_prompt = None
            self.settings_page.set_update_state("", busy=False, has_update=False)
            self._sync_update_badge()

    def _auto_check_updates(self):
        if platform_ops.IS_WINDOWS and win_updater.should_auto_check():
            self.check_updates(manual=False)

    def check_updates(self, manual=True, fallback_info=None, allow_skip_on_manual=False):
        if not platform_ops.IS_WINDOWS or self.update_busy:
            return
        self.update_busy = True
        if manual:
            self.settings_page.set_update_state("正在检查更新…", busy=True)

        def run():
            return win_updater.check_for_update(record=True)

        def done(ok, value):
            self.update_busy = False
            if not ok:
                if fallback_info:
                    self.settings_page.set_update_state(f"发现新版本 v{fallback_info['latest']}", busy=False, has_update=True)
                    self.open_update_dialog(fallback_info, allow_skip=True)
                    return
                if manual:
                    self.settings_page.set_update_state("检查失败", busy=False, has_update=False)
                    QMessageBox.warning(self, "检查更新失败", str(value) or "暂时无法连接 GitHub，请稍后重试。")
                return
            info = value
            if not info.get("has_update"):
                self.available_update = None
                self.pending_update_prompt = None
                self._sync_update_badge()
                if manual:
                    self.settings_page.set_update_state(f"已是最新（v{info['current']}）", busy=False, has_update=False)
                return
            if not manual and win_updater.skipped_version() == info["latest"]:
                self.pending_update_prompt = None
                return
            self.available_update = info
            self._sync_update_badge()
            if manual:
                self.pending_update_prompt = None
                win_updater.set_prompted_version(info["latest"])
                self.open_update_dialog(info, allow_skip=allow_skip_on_manual)
            else:
                self._maybe_prompt_update(info)

        self.bridge.run(run, done)

    def exit_for_update(self):
        """Shut down local core and exit while preserving power state so the new build resumes proxy."""
        self.quit_requested = True
        self.timer.stop()
        self.update_timer.stop()
        self.update_poll_timer.stop()
        if self.tray is not None:
            self.tray.hide()
        if platform_ops.IS_WINDOWS:
            import win_supervisor
            win_supervisor.get_supervisor().shutdown()
        QApplication.quit()

    def on_session_ending(self, _manager=None):
        """Release Windows system proxy on OS shutdown/logoff without clearing saved power preference."""
        self.quit_requested = True
        self.timer.stop()
        self.update_timer.stop()
        self.update_poll_timer.stop()
        if platform_ops.IS_WINDOWS:
            try:
                import win_proxy
                win_proxy.direct()
            except Exception:
                pass
            try:
                import win_supervisor
                win_supervisor.get_supervisor().shutdown()
            except Exception:
                pass

    def quit_ferry(self):
        self.quit_requested = True
        if not self.power_busy:
            proxy = route_tool._desktop_proxy()
            cleanup = False
            try:
                cleanup = bool(proxy.backup())
            except Exception:
                cleanup = False
            if cleanup or (power.managed_unit() and (self.power_state != "stopped" or not subscription.stopped())):
                self.change_power(False)
            else:
                if platform_ops.IS_WINDOWS:
                    import win_supervisor
                    win_supervisor.get_supervisor().shutdown()
                QApplication.quit()

    def closeEvent(self, event):
        if not self.quit_requested and self.tray is not None and self.tray.isVisible():
            event.ignore()
            self.hide()
            return
        if not self.quit_requested:
            event.ignore()
            self.quit_ferry()
            return
        event.accept()

    def _on_timer(self):
        if not self.isVisible():
            if not self.power_busy:
                unit = power.managed_unit()
                self.power_state = power.runtime_state(unit) if unit else "stopped"
                self._render_power()
            return
        self.refresh_all()

    def refresh_all(self):
        self._sync_pending_target()
        if not self.power_busy:
            unit = power.managed_unit()
            self.power_state = power.runtime_state(unit) if unit else "stopped"
            self._render_power()
        self.rail_mode.setText(
            "独立订阅" if subscription.enabled()
            else ("Clash 兼容模式" if route_tool.control.verge_configured() else "尚未添加订阅")
        )
        self._render_check_button()
        current = self.stack.currentWidget()
        if current is self.home_page:
            self.home_page.refresh(self.theme_mode)
        elif current is self.service_page:
            self.service_page.refresh()
        elif current is self.detail_page:
            self.detail_page.refresh()
        elif current is self.sources_page:
            self.sources_page.refresh()
        elif current is self.proxy_page:
            self.proxy_page.refresh()
        elif current is self.connections_page:
            self.connections_page.refresh()
        elif current is self.stats_page:
            self.stats_page.refresh()
        elif current is self.settings_page:
            self.settings_page.refresh()


def show(argv=None, start_minimized=False):
    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)

    # Single-instance guard: bring existing tray/window to front if already running.
    server_name = "ferry-desktop-instance"
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(250):
        probe.write(b"show")
        probe.waitForBytesWritten(250)
        probe.disconnectFromServer()
        return 0

    QLocalServer.removeServer(server_name)
    server = QLocalServer()
    win = FerryMainWindow()
    app.commitDataRequest.connect(win.on_session_ending)
    if server.listen(server_name):
        def _on_peer():
            client = server.nextPendingConnection()
            if client is not None:
                client.close()
                client.deleteLater()
            win.present_window()
        server.newConnection.connect(_on_peer)
        app.aboutToQuit.connect(server.close)
    if not (start_minimized and win.tray is not None and win.tray.isVisible()):
        win.show()
        win.present_window()
    return app.exec()


if __name__ == "__main__":
    sys.exit(show())
