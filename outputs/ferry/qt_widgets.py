"""Shared PySide6 widgets, vector glyph icons, switches, trend chart and background runner."""
import math
import threading
import time

from PySide6.QtCore import QObject, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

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
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if value < 1024 or unit == "EiB":
            return f"{value:.1f}".rstrip("0").rstrip(".") + " " + unit
        value /= 1024
    return "—"


def error_text(code):
    names = {"timeout": "超时", "connect": "连接失败", "tls": "TLS 握手失败",
             "challenge": "出现验证页面", "region-block": "地区受限",
             "region-unsupported": "不支持地区", "unexpected-page": "返回了其他页面",
             "unexpected-auth-response": "认证入口返回内容异常", "empty-reply": "未收到响应",
             "unsupported-node-config": "当前内核不支持该节点配置"}
    return " / ".join(names.get(part, part) for part in str(code).split(" / "))


def app_icon():
    path = platform_ops.resource_dir() / "ferry.png"
    return QIcon(str(path)) if path.is_file() else QIcon()


def app_pixmap(size=30):
    path = platform_ops.resource_dir() / "ferry.png"
    if not path.is_file():
        return QPixmap()
    dpr = 2
    pix = QPixmap(str(path)).scaled(
        size * dpr, size * dpr,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    pix.setDevicePixelRatio(dpr)
    return pix


def brand_pixmap(preset_title, size=24):
    path = platform_ops.resource_dir() / "brand" / f"{preset_title}.png"
    if not path.is_file():
        return QPixmap()
    dpr = 2
    pix = QPixmap(str(path)).scaled(
        size * dpr, size * dpr,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    pix.setDevicePixelRatio(dpr)
    return pix


def brand_icon(preset_title, size=24):
    pix = brand_pixmap(preset_title, size)
    return QIcon(pix) if not pix.isNull() else QIcon()


def glyph_pixmap(name, color, size=18, badge=False):
    """Render crisp HiDPI monochrome vector icons matching Linux GTK symbolic glyphs."""
    dpr = 2
    pix = QPixmap(size * dpr, size * dpr)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(dpr * size / 24.0, dpr * size / 24.0)
    col = QColor(color)
    pen = QPen(col, 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    if name == "home":
        roof = QPainterPath(QPointF(3.5, 11.2))
        roof.lineTo(12.0, 4.0)
        roof.lineTo(20.5, 11.2)
        p.drawPath(roof)
        body = QPainterPath(QPointF(6.0, 10.5))
        body.lineTo(6.0, 19.5)
        body.lineTo(18.0, 19.5)
        body.lineTo(18.0, 10.5)
        p.drawPath(body)
        p.drawRect(QRectF(10.0, 14.0, 4.0, 5.5))
    elif name == "sources":
        folder = QPainterPath(QPointF(3.5, 6.5))
        folder.lineTo(9.2, 6.5)
        folder.lineTo(11.2, 8.8)
        folder.lineTo(20.5, 8.8)
        folder.lineTo(20.5, 16.8)
        folder.lineTo(3.5, 16.8)
        folder.closeSubpath()
        p.drawPath(folder)
        p.drawLine(QPointF(12.0, 16.8), QPointF(12.0, 20.0))
        p.drawLine(QPointF(6.0, 20.0), QPointF(18.0, 20.0))
    elif name == "stats":
        p.drawRoundedRect(QRectF(3.5, 5.0, 17.0, 13.5), 2.2, 2.2)
        wave = QPainterPath(QPointF(6.0, 13.0))
        wave.lineTo(8.8, 13.0)
        wave.lineTo(10.5, 9.0)
        wave.lineTo(13.2, 15.2)
        wave.lineTo(15.2, 11.6)
        wave.lineTo(18.0, 11.6)
        p.drawPath(wave)
    elif name == "proxy":
        p.setBrush(col)
        p.drawRoundedRect(QRectF(9.5, 3.8, 5.0, 4.2), 1.0, 1.0)
        p.drawRoundedRect(QRectF(3.5, 16.0, 5.0, 4.2), 1.0, 1.0)
        p.drawRoundedRect(QRectF(15.5, 16.0, 5.0, 4.2), 1.0, 1.0)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawLine(QPointF(12.0, 8.0), QPointF(12.0, 12.2))
        p.drawLine(QPointF(6.0, 12.2), QPointF(18.0, 12.2))
        p.drawLine(QPointF(6.0, 12.2), QPointF(6.0, 16.0))
        p.drawLine(QPointF(18.0, 12.2), QPointF(18.0, 16.0))
    elif name == "connections":
        for y in (7.0, 12.0, 17.0):
            p.drawRect(QRectF(4.2, y - 1.2, 2.4, 2.4))
            p.drawLine(QPointF(9.8, y), QPointF(19.8, y))
    elif name == "settings":
        p.drawEllipse(QPointF(12.0, 12.0), 3.4, 3.4)
        p.drawEllipse(QPointF(12.0, 12.0), 6.8, 6.8)
        for i in range(8):
            angle = i * math.pi / 4.0
            x1 = 12.0 + math.cos(angle) * 6.8
            y1 = 12.0 + math.sin(angle) * 6.8
            x2 = 12.0 + math.cos(angle) * 9.3
            y2 = 12.0 + math.sin(angle) * 9.3
            p.drawLine(QPointF(x1, y1), QPointF(x2, y2))
    elif name == "power":
        p.drawLine(QPointF(12.0, 3.8), QPointF(12.0, 11.2))
        rect = QRectF(5.2, 5.8, 13.6, 13.6)
        p.drawArc(rect, 130 * 16, 280 * 16)
    elif name == "play":
        tri = QPainterPath(QPointF(7.5, 5.2))
        tri.lineTo(18.5, 12.0)
        tri.lineTo(7.5, 18.8)
        tri.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPath(tri)
    elif name == "refresh":
        rect = QRectF(5.0, 5.0, 14.0, 14.0)
        p.drawArc(rect, 40 * 16, 290 * 16)
        arr = QPainterPath(QPointF(16.0, 5.0))
        arr.lineTo(19.5, 5.5)
        arr.lineTo(18.2, 9.2)
        p.drawPath(arr)
    elif name == "back":
        chev = QPainterPath(QPointF(14.8, 5.5))
        chev.lineTo(8.5, 12.0)
        chev.lineTo(14.8, 18.5)
        p.drawPath(chev)
    elif name == "chevron_right":
        chev = QPainterPath(QPointF(9.5, 6.5))
        chev.lineTo(15.0, 12.0)
        chev.lineTo(9.5, 17.5)
        p.drawPath(chev)
    elif name == "primary_route":
        p.drawLine(QPointF(8.5, 5.5), QPointF(8.5, 17.5))
        p.drawLine(QPointF(5.5, 8.8), QPointF(8.5, 5.5))
        p.drawLine(QPointF(11.5, 8.8), QPointF(8.5, 5.5))
        p.drawLine(QPointF(15.5, 6.5), QPointF(15.5, 18.5))
        p.drawLine(QPointF(12.5, 15.2), QPointF(15.5, 18.5))
        p.drawLine(QPointF(18.5, 15.2), QPointF(15.5, 18.5))
    elif name == "backup_route":
        p.drawEllipse(QPointF(12.0, 12.0), 7.8, 7.8)
        p.drawEllipse(QPointF(12.0, 12.0), 3.6, 7.8)
        p.drawLine(QPointF(4.4, 12.0), QPointF(19.6, 12.0))
    elif name == "shield":
        path = QPainterPath(QPointF(12.0, 3.8))
        path.lineTo(19.0, 6.8)
        path.lineTo(19.0, 12.2)
        path.quadTo(19.0, 17.6, 12.0, 20.5)
        path.quadTo(5.0, 17.6, 5.0, 12.2)
        path.lineTo(5.0, 6.8)
        path.closeSubpath()
        p.drawPath(path)

    if badge:
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(Qt.GlobalColor.transparent)
        p.drawEllipse(QPointF(19.2, 4.8), 4.6, 4.6)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        p.setBrush(QColor("#e53935"))
        p.drawEllipse(QPointF(19.2, 4.8), 3.3, 3.3)

    p.end()
    pix.setDevicePixelRatio(dpr)
    return pix


def glyph_icon(name, color, size=18, badge=False):
    return QIcon(glyph_pixmap(name, color, size, badge=badge))


def make_label(text="", role=None, wrap=True):
    lbl = QLabel(text)
    lbl.setWordWrap(wrap)
    if role:
        lbl.setProperty("role", role)
    return lbl


def set_prop(widget, name, value):
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


def make_card(margins=(16, 14, 16, 14), spacing=10, role="panelPad"):
    card = QFrame()
    card.setProperty("role", role)
    layout = QVBoxLayout(card)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return card, layout


def make_divider(role="divider"):
    line = QFrame()
    line.setProperty("role", role)
    line.setFixedHeight(1)
    return line


class ElidedLabel(QLabel):
    """Single-line label that smoothly elides long node names without expanding cards."""

    def __init__(self, text="", role=None, parent=None):
        super().__init__(parent)
        self._full_text = str(text)
        if role:
            self.setProperty("role", role)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)
        self._apply_elide()

    def text(self):
        return self._full_text

    def setText(self, text):
        self._full_text = str(text)
        self._apply_elide()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_elide()

    def _apply_elide(self):
        fm = self.fontMetrics()
        width = max(24, self.width() - 2) if self.width() > 24 else 400
        super().setText(fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, width))


class ToggleSwitch(QAbstractButton):
    """Clean pill toggle switch matching GTK/macOS switches in Ferry's Linux UI."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(40, 22)
        self._theme_mode = "system"
        self._hovered = False

    def set_theme_mode(self, mode):
        self._theme_mode = mode
        self.update()

    def sizeHint(self):
        return QSize(40, 22)

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        pal = qt_theme.palette(self._theme_mode)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        r = h / 2.0
        checked = self.isChecked()
        enabled = self.isEnabled()

        if checked:
            track = QColor(pal["primary"])
            border = QColor(pal["primary"])
        else:
            track = QColor(pal["segment"])
            border = QColor(pal["stroke"])
        if not enabled:
            track.setAlphaF(0.45)
            border.setAlphaF(0.45)

        if self._hovered and enabled:
            ring = QColor(pal["blue"])
            ring.setAlphaF(0.18)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ring)
            p.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)

        track_rect = QRectF(1.0, 1.0, w - 2.0, h - 2.0)
        p.setPen(QPen(border, 1.0))
        p.setBrush(track)
        p.drawRoundedRect(track_rect, (h - 2.0) / 2.0, (h - 2.0) / 2.0)

        knob_d = h - 6.0
        knob_x = (w - knob_d - 3.0) if checked else 3.0
        knob_y = 3.0
        p.setPen(QPen(QColor(0, 0, 0, 28), 0.8))
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QRectF(knob_x, knob_y, knob_d, knob_d))
        p.end()


class FerryComboBox(QComboBox):
    """QComboBox with crisp custom-drawn downward chevron matching Linux GTK."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._theme_mode = "system"

    def set_theme_mode(self, mode):
        self._theme_mode = mode
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        pal = qt_theme.palette(self._theme_mode)
        color = QColor(pal["secondary"] if not self.isEnabled() else pal["muted"])
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(color, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        cx = self.width() - 14.0
        cy = self.height() / 2.0
        path = QPainterPath(QPointF(cx - 3.8, cy - 1.8))
        path.lineTo(cx, cy + 2.2)
        path.lineTo(cx + 3.8, cy - 1.8)
        p.drawPath(path)
        p.end()


class SegmentedControl(QFrame):
    """Horizontal exclusive segmented button group (outline or pill style)."""
    changed = Signal(object)

    def __init__(self, options, style="pill", parent=None):
        super().__init__(parent)
        self.setProperty("role", "outlineSegment" if style == "outline" else "pillSegment")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0) if style == "outline" else lay.setContentsMargins(3, 3, 3, 3)
        lay.setSpacing(0 if style == "outline" else 2)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons = {}
        self._values = []
        total = len(options)
        for idx, (value, title) in enumerate(options):
            btn = QPushButton(title)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            if style == "outline":
                pos = "first" if idx == 0 else ("last" if idx == total - 1 else "mid")
                btn.setProperty("segPos", pos)
            self._group.addButton(btn, idx)
            self._buttons[value] = btn
            self._values.append(value)
            lay.addWidget(btn)
        if self._values:
            self._buttons[self._values[0]].setChecked(True)
        self._group.idClicked.connect(self._on_clicked)

    def _on_clicked(self, idx):
        if 0 <= idx < len(self._values):
            self.changed.emit(self._values[idx])

    def value(self):
        idx = self._group.checkedId()
        return self._values[idx] if 0 <= idx < len(self._values) else None

    def set_value(self, value):
        btn = self._buttons.get(value)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)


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
    """Custom QPainter 1-hour latency trend chart matching Linux Cairo TrendPlot."""

    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.service = service
        self.points = []
        self.end = time.time()
        self.upper = 1.0
        self.theme_mode = "system"
        self.hover_x = None
        self.setFixedHeight(60)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

    def set_data(self, report_or_points, now, theme_mode="system", upper=None):
        self.theme_mode = theme_mode
        if isinstance(report_or_points, dict):
            self.points = trend_samples(report_or_points, now)
        else:
            self.points = list(report_or_points)
        self.end = now
        if upper is not None:
            self.upper = max(1.0, float(upper))
        else:
            values = [p["seconds"] for p in self.points if p["seconds"] is not None]
            self.upper = max(1.0, float(math.ceil(max(values, default=1.0))))
        self.update()

    def _x(self, stamp):
        width = max(1.0, self.width() - 12.0)
        return 6.0 + (1.0 - (self.end - stamp) / TREND_WINDOW) * width

    def _nearest(self, x):
        if x is None or not self.points:
            return None
        point = min(self.points, key=lambda p: abs(self._x(p["ts"]) - x))
        return point if abs(self._x(point["ts"]) - x) <= 12 else None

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
        if not self.points:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        top, bottom = 5.0, h - 13.0
        if bottom <= top or w <= 12:
            return
        pal = qt_theme.palette(self.theme_mode)
        ink = QColor(pal["trend_" + self.service])
        grid = QColor(pal["secondary"])
        warning = QColor(pal["warning"])

        grid_color = QColor(grid)
        grid_color.setAlphaF(0.18)
        grid_pen = QPen(grid_color, 1.0)
        grid_pen.setDashPattern([2.0, 4.0])
        painter.setPen(grid_pen)
        for y in (top, (top + bottom) / 2.0, bottom):
            yy = int(y) + 0.5
            painter.drawLine(QPointF(6.0, yy), QPointF(w - 6.0, yy))

        def y_of(point):
            return bottom - (bottom - top) * point["seconds"] / self.upper

        def draw_run(run):
            if not run:
                return
            if len(run) == 1:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(ink)
                painter.drawEllipse(QPointF(*run[0]), 2.0, 2.0)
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
            c0.setAlphaF(0.20)
            c1 = QColor(ink)
            c1.setAlphaF(0.025)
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
            guide.setAlphaF(0.40)
            painter.setPen(QPen(guide, 1.0))
            painter.drawLine(QPointF(fx, top), QPointF(fx, bottom))
        if focus["seconds"] is not None:
            fy = y_of(focus)
            halo = QColor(ink)
            halo.setAlphaF(0.17)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(QPointF(fx, fy), 5.0, 5.0)
            painter.setBrush(ink)
            painter.drawEllipse(QPointF(fx, fy), 2.6, 2.6)


class TrendTile(QFrame):
    """Tinted response-trend tile faithfully matching Linux HomeView TrendTile."""

    def __init__(self, key, preset_title, parent=None):
        super().__init__(parent)
        self.key = key
        self.setProperty("role", "trendTile")
        self.setProperty("service", key)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 11, 12, 6)
        lay.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(6)
        logo = QLabel()
        logo.setPixmap(brand_pixmap(preset_title, 19))
        logo.setFixedSize(19, 19)
        head.addWidget(logo)
        head.addWidget(make_label(SERVICE_NAMES[key], "trendService", wrap=False))
        head.addStretch()
        self.stamp = make_label("", "trendStamp", wrap=False)
        head.addWidget(self.stamp)
        lay.addLayout(head)

        reading_box = QWidget()
        reading_box.setFixedHeight(35)
        reading_row = QHBoxLayout(reading_box)
        reading_row.setContentsMargins(0, 0, 0, 0)
        reading_row.setSpacing(4)
        self.value = make_label("暂无复核", "trendReading", wrap=False)
        self.unit = make_label("", "trendUnit", wrap=False)
        self.value.setToolTip("最近一次主线复核中，两个入口的最慢响应耗时。")
        reading_row.addWidget(self.value, 0, Qt.AlignmentFlag.AlignBottom)
        reading_row.addWidget(self.unit, 0, Qt.AlignmentFlag.AlignBottom)
        reading_row.addStretch()
        lay.addWidget(reading_box)

        self.plot = TrendPlot(key)
        lay.addWidget(self.plot)

    def update_tile(self, points, now, upper, theme_mode="system"):
        latest = points[-1] if points else None
        seconds = latest["seconds"] if latest else None
        stamp = time.strftime("%H:%M", time.localtime(latest["ts"])) if latest else ""
        self.stamp.setText(stamp)
        self.stamp.setToolTip("最近复核 " + stamp if stamp else "")
        if seconds is None:
            state = "failed" if latest else "missing"
            self.value.setText("探测失败" if latest else "暂无复核")
            self.unit.setText("")
        else:
            state = "ok"
            self.value.setText(f"{seconds:.2f}")
            self.unit.setText("秒")
        set_prop(self.value, "state", state)
        self.plot.set_data(points, now, theme_mode, upper=upper)
