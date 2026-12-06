"""PySide6 (Qt6) desktop window and system tray for Ferry (Windows & cross-platform)."""
import sys

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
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
    ConnectionsPage,
    HomePage,
    ProxyPage,
    ServicePage,
    SettingsPage,
    SourcesPage,
    StatsPage,
)
from qt_widgets import APP_NAME, SERVICE_NAMES, AsyncBridge, app_icon, brand_icon, make_label
import route_tool
import storage
import subscription
from targets import PRESETS


class FerryMainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1120, 740)
        self.setMinimumSize(720, 500)

        self.bridge = AsyncBridge(self)
        self.theme_mode = storage.preferences().get("theme", "system")
        self.power_state = "stopped"
        self.power_busy = False
        self.quit_requested = False

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header bar
        header = QWidget()
        header.setObjectName("FerryHeader")
        header.setFixedHeight(54)
        h_lay = QHBoxLayout(header)
        h_lay.setContentsMargins(16, 0, 16, 0)
        h_lay.setSpacing(10)
        logo = make_label(APP_NAME, "brand")
        h_lay.addWidget(logo)
        h_lay.addStretch()
        self.check_btn = QPushButton("开始检测")
        self.check_btn.setProperty("role", "primary")
        self.check_btn.clicked.connect(self.start_check)
        self.power_btn = QPushButton("启动代理")
        self.power_btn.clicked.connect(self.toggle_power)
        h_lay.addWidget(self.check_btn)
        h_lay.addWidget(self.power_btn)
        root.addWidget(header)

        # Body: sidebar + stacked pages
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        sidebar = QWidget()
        sidebar.setObjectName("FerrySidebar")
        sidebar.setFixedWidth(188)
        s_lay = QVBoxLayout(sidebar)
        s_lay.setContentsMargins(10, 12, 10, 12)
        s_lay.setSpacing(4)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons = {}

        def add_nav(key, text, icon=None):
            btn = QPushButton(text)
            btn.setProperty("role", "nav")
            btn.setCheckable(True)
            if icon is not None:
                btn.setIcon(icon)
            btn.clicked.connect(lambda _=False, k=key: self.navigate(k))
            self.nav_group.addButton(btn)
            self.nav_buttons[key] = btn
            s_lay.addWidget(btn)

        add_nav("home", "首页")
        s_lay.addWidget(self._divider())
        for key, spec in PRESETS.items():
            add_nav(f"service:{key}", SERVICE_NAMES[key], brand_icon(spec.title, 20))
        s_lay.addWidget(self._divider())
        add_nav("sources", "订阅管理")
        add_nav("proxy", "本地代理")
        add_nav("connections", "最近连接")
        add_nav("stats", "订阅统计")
        s_lay.addStretch()
        add_nav("settings", "设置")
        body.addWidget(sidebar)

        self.stack = QStackedWidget()
        self.home_page = HomePage(self)
        self.service_page = ServicePage(self)
        self.sources_page = SourcesPage(self)
        self.proxy_page = ProxyPage(self)
        self.connections_page = ConnectionsPage(self)
        self.stats_page = StatsPage(self)
        self.settings_page = SettingsPage(self)

        self.pages = {
            "home": self.home_page,
            "service": self.service_page,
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
        self.timer.setInterval(1200)
        self.timer.timeout.connect(self.refresh_all)
        self.timer.start()

        # On Windows, resume the local proxy automatically if it was left enabled.
        if platform_ops.IS_WINDOWS and subscription.enabled() and not subscription.stopped():
            self.change_power(True)
        else:
            self.refresh_all()

    def _divider(self):
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFixedHeight(1)
        return line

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
        quit_act = QAction("退出 Ferry", self)
        quit_act.triggered.connect(self.quit_ferry)
        menu.addAction(open_act)
        menu.addAction(self.tray_power_act)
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

    def apply_theme(self, mode):
        self.theme_mode = mode
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(qt_theme.stylesheet(mode))

    def navigate(self, target):
        if target.startswith("service:"):
            preset = target.split(":", 1)[1]
            self.nav_buttons[target].setChecked(True)
            self.service_page.set_preset(preset)
            self.stack.setCurrentWidget(self.service_page)
        else:
            if target in self.nav_buttons:
                self.nav_buttons[target].setChecked(True)
            self.stack.setCurrentWidget(self.pages[target])
        self.refresh_all()

    def open_service(self, preset):
        self.navigate(f"service:{preset}")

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
        self.check_btn.setEnabled(False)

        def run():
            route_tool.request_full(preset)

        def done(ok, err):
            self.check_btn.setEnabled(True)
            if not ok:
                QMessageBox.warning(self, "未能开始检测", str(err))
            self.refresh_all()

        self.bridge.run(run, done)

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
                box.setText(str(err) if isinstance(err, RuntimeError) else "请检查后台代理状态并重试。")
                retry = box.addButton("重试", QMessageBox.ButtonRole.AcceptRole)
                box.addButton("关闭", QMessageBox.ButtonRole.RejectRole)
                box.exec()
                if box.clickedButton() is retry:
                    self.change_power(start)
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

    def refresh_all(self):
        if not self.power_busy:
            unit = power.managed_unit()
            self.power_state = power.runtime_state(unit) if unit else "stopped"
            self._render_power()
        self.check_btn.setEnabled(not subscription.stopped() and bool(power.managed_unit()))
        current = self.stack.currentWidget()
        if current is self.home_page:
            self.home_page.refresh(self.theme_mode)
        elif current is self.service_page:
            self.service_page.refresh()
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


def show(argv=None):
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
    if server.listen(server_name):
        def _on_peer():
            client = server.nextPendingConnection()
            if client is not None:
                client.close()
                client.deleteLater()
            win.present_window()
        server.newConnection.connect(_on_peer)
        app.aboutToQuit.connect(server.close)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(show())
