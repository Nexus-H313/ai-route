"""Shared PySide6 widgets, trend chart painter, formatters and background runner."""
import math
import threading
import time

from PySide6.QtCore import QObject, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QFrame, QLabel, QSizePolicy, QToolTip, QVBoxLayout, QWidget

import platform_ops
import qt_theme

APP_NAME = "Ferry"
SERVICE_NAMES = {"gemini": "Gemini", "claude": "Claude", "openai": "GPT"}
TREND_WINDOW = 3600
MAX_LINE_GAP = 900


def clock(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "尚无记录"


def duration(value):
    return "—" if value is None else f"{value:.2f} 秒"


def format_bytes(size):
    if size is None or size < 0:
        return "—"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    return "—"


def error_text(code):
    names = {"timeout": "超时", "connect": "连接失败", "tls": "TLS 握手失败",
             "challenge": "出现验证页面", "region-block": "地区受限", "unexpected-page": "返回了其他页面",
             "unexpected-auth-response": "认证入口返回内容异常", "empty-reply": "未收到响应",
             "unsupported-node-config": "当前内核不支持该节点配置"}
    return " / ".join(names.get(part, part) for part in str(code).split(" / "))


def app_icon():
    path = platform_ops.resource_dir() / "ferry.png"
    return QIcon(str(path)) if path.is_file() else QIcon()


def brand_icon(preset_title, size=22):
    path = platform_ops.resource_dir() / "brand" / f"{preset_title}.png"
    if not path.is_file():
        return QIcon()
    pix = QPixmap(str(path)).scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation)
    return QIcon(pix)


def make_label(text="", role=None, wrap=True):
    lbl = QLabel(text)
    lbl.setWordWrap(wrap)
    if role:
        lbl.setProperty("role", role)
    return lbl


def make_card(margins=(16, 14, 16, 14), spacing=8):
    card = QFrame()
    card.setProperty("role", "card")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return card, layout


class AsyncBridge(QObject):
    """Marshal background worker completions safely back onto the Qt UI thread."""
    finished = Signal(object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._callbacks = {}
        self._next_id = 0
        self.finished.connect(self._dispatch)

    def run(self, fn, on_done):
        self._next_id += 1
        token = self._next_id
        self._callbacks[token] = on_done

        def worker():
            try:
                result = (True, fn())
            except Exception as err:
                result = (False, err)
            self.finished.emit(token, result)

        threading.Thread(target=worker, daemon=True).start()

    def _dispatch(self, token, payload):
        cb = self._callbacks.pop(token, None)
        if cb is not None:
            ok, value = payload
            cb(ok, value)


def trend_samples(report, now):
    points = []
    for point in report.get("trend", []):
        if not isinstance(point, dict) or "seconds" not in point:
            continue
        stamp, value = point.get("ts"), point["seconds"]
        if type(stamp) not in (int, float) or not now - TREND_WINDOW <= stamp <= now:
            continue
        if value is not None and (type(value) not in (float, int) or not math.isfinite(value) or value < 0):
            continue
        points.append(point)
    return sorted(points, key=lambda p: p["ts"])


class TrendPlot(QWidget):
    """Custom QPainter 1-hour latency trend chart with failure markers and tooltips."""

    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.service = service
        self.points = []
        self.end = time.time()
        self.upper = 1.0
        self.theme_mode = "system"
        self.hover_x = None
        self.setMinimumHeight(68)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

    def set_data(self, report, now, theme_mode="system"):
        self.theme_mode = theme_mode
        self.points = trend_samples(report, now)
        self.end = now
        values = [p["seconds"] for p in self.points if p["seconds"] is not None]
        self.upper = max(1.0, max(values) * 1.15) if values else 1.0
        self.update()

    def _x(self, stamp):
        width = max(1.0, self.width() - 12.0)
        return 6.0 + (1.0 - (self.end - stamp) / TREND_WINDOW) * width

    def _nearest(self, x):
        if x is None or not self.points:
            return None
        point = min(self.points, key=lambda p: abs(self._x(p["ts"]) - x))
        return point if abs(self._x(point["ts"]) - x) <= 14 else None

    def mouseMoveEvent(self, event):
        self.hover_x = event.position().x()
        point = self._nearest(self.hover_x)
        if point is not None:
            stamp = time.strftime("%H:%M:%S", time.localtime(point["ts"]))
            result = "探测失败" if point["seconds"] is None else f"{point['seconds']:.2f} 秒"
            tip = f"{SERVICE_NAMES[self.service]}   {stamp}\n{result}"
            if point.get("node"):
                tip += "  ·  " + str(point["node"])
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        else:
            QToolTip.hideText()
        self.update()

    def leaveEvent(self, event):
        self.hover_x = None
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        top, bottom = 6.0, h - 12.0
        if bottom <= top or w <= 12:
            return
        pal = qt_theme.palette(self.theme_mode)
        ink = QColor(pal["trend_" + self.service])
        grid = QColor(pal["secondary"])
        warning = QColor(pal["warning"])

        grid_color = QColor(grid)
        grid_color.setAlphaF(0.22)
        grid_pen = QPen(grid_color, 1.0, Qt.PenStyle.DashLine)
        painter.setPen(grid_pen)
        for y in (top, (top + bottom) / 2.0, bottom):
            painter.drawLine(QPointF(6.0, y), QPointF(w - 6.0, y))

        if not self.points:
            painter.setPen(QColor(pal["muted"]))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "暂无近 1 小时数据")
            return

        def y_of(point):
            return bottom - (bottom - top) * point["seconds"] / self.upper

        def draw_run(run):
            if not run:
                return
            if len(run) == 1:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(ink)
                painter.drawEllipse(QPointF(*run[0]), 2.2, 2.2)
                return
            line_path = QPainterPath(QPointF(*run[0]))
            for x, y in run[1:]:
                line_path.lineTo(QPointF(x, y))
            area_path = QPainterPath(line_path)
            area_path.lineTo(QPointF(run[-1][0], bottom))
            area_path.lineTo(QPointF(run[0][0], bottom))
            area_path.closeSubpath()
            grad = QLinearGradient(0, top, 0, bottom)
            c0 = QColor(ink)
            c0.setAlphaF(0.22)
            c1 = QColor(ink)
            c1.setAlphaF(0.02)
            grad.setColorAt(0.0, c0)
            grad.setColorAt(1.0, c1)
            painter.fillPath(area_path, grad)
            pen = QPen(ink, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(line_path)

        run = []
        prev = None
        for point in self.points:
            x = self._x(point["ts"])
            if (point["seconds"] is None or (prev is not None and (
                    point.get("node") != prev.get("node") or point["ts"] - prev["ts"] > MAX_LINE_GAP))):
                draw_run(run)
                run = []
            if point["seconds"] is None:
                y = bottom + 5.0
                painter.setPen(QPen(warning, 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                diamond = QPainterPath(QPointF(x, y - 2.6))
                diamond.lineTo(QPointF(x + 2.6, y))
                diamond.lineTo(QPointF(x, y + 2.6))
                diamond.lineTo(QPointF(x - 2.6, y))
                diamond.closeSubpath()
                painter.drawPath(diamond)
            else:
                run.append((x, y_of(point)))
            prev = point
        draw_run(run)

        hover = self._nearest(self.hover_x)
        focus = hover or self.points[-1]
        fx = self._x(focus["ts"])
        if hover is not None:
            guide = QColor(grid)
            guide.setAlphaF(0.42)
            painter.setPen(QPen(guide, 1.0))
            painter.drawLine(QPointF(fx, top), QPointF(fx, bottom))
        if focus["seconds"] is not None:
            fy = y_of(focus)
            halo = QColor(ink)
            halo.setAlphaF(0.2)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(QPointF(fx, fy), 5.0, 5.0)
            painter.setBrush(ink)
            painter.drawEllipse(QPointF(fx, fy), 2.6, 2.6)
