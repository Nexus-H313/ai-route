"""Shared GTK widgets and display formatters for Ferry windows."""
from pathlib import Path
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import GdkPixbuf, GObject, Gtk

from targets import PRESETS

APP_NAME = "Ferry"


def styled(widget, css_class):
    widget.get_style_context().add_class(css_class)
    return widget


def icon(name, size=Gtk.IconSize.BUTTON):
    return Gtk.Image.new_from_icon_name(name, size)


def brand_pixbuf(preset, size):
    path = Path(__file__).with_name("brand") / (preset.title + ".png")
    return GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), size, size, True)


def label(text="", muted=False):
    widget = Gtk.Label(label=text, xalign=0)
    widget.set_line_wrap(True)
    if muted:
        styled(widget, "route-muted")
    return widget


def clock(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "尚无记录"


def duration(value):
    return "—" if value is None else f"{value:.2f} 秒"


def error_text(code):
    names = {"timeout": "超时", "connect": "连接失败", "tls": "TLS 握手失败",
             "challenge": "出现验证页面", "region-block": "地区受限",
             "region-unsupported": "不支持地区", "unexpected-page": "返回了其他页面",
             "unexpected-auth-response": "认证入口返回内容异常", "empty-reply": "未收到响应",
             "unsupported-node-config": "当前内核不支持该节点配置"}
    return " / ".join(names.get(part, part) for part in code.split(" / "))


class TargetSelector(Gtk.Box):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self.buttons = {}
        first = None
        for key, spec in PRESETS.items():
            button = styled(Gtk.RadioButton.new_from_widget(first), "route-nav-row")
            row = Gtk.Box(spacing=11)
            symbol = Gtk.Image.new_from_pixbuf(brand_pixbuf(spec, 27))
            symbol.set_valign(Gtk.Align.CENTER)
            row.pack_start(symbol, False, False, 0)
            row.pack_start(styled(label(spec.title), "route-nav-name"), True, True, 0)
            button.add(row)
            button.get_accessible().set_name(spec.title)
            first = first or button
            button.set_mode(False)
            button.set_tooltip_text(spec.description)
            button.connect("toggled", self.toggled)
            self.pack_start(button, False, False, 0)
            self.buttons[key] = button
        self.labels = [button.get_child().get_children()[1] for button in self.buttons.values()]

    def toggled(self, button):
        if button.get_active():
            self.emit("changed")

    def get_active_id(self):
        return next((key for key, button in self.buttons.items() if button.get_active()), None)

    def set_active_id(self, key):
        if key in self.buttons:
            self.buttons[key].set_active(True)
