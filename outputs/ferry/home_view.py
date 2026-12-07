"""Read-only service dashboard. Each card opens the existing route controls."""
import math
import time
import cairo
from gi.repository import Gdk, Gtk, Pango

from management_view import button, card, page, style, text
from targets import PRESETS
from ranking import PAIR_GAP_SECONDS


def value_label(css):
    label = text("", css)
    label.set_line_wrap(False)
    label.set_ellipsize(Pango.EllipsizeMode.END)
    label.set_width_chars(8)
    return label


SERVICE_NAMES = {"gemini": "Gemini", "claude": "Claude", "openai": "GPT"}
TREND_WINDOW = 3600
MAX_LINE_GAP = 900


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


class TrendPlot(Gtk.DrawingArea):
    def __init__(self, service):
        super().__init__()
        self.service = service
        self.points = []
        self.end, self.upper = 0, 1
        self.pointer_x = None
        self.set_size_request(40, 54)
        self.set_hexpand(True)
        self.get_accessible().set_name(SERVICE_NAMES[service] + " 主线响应趋势")
        self.set_has_tooltip(True)
        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.connect("motion-notify-event", self.motion)
        self.connect("leave-notify-event", self.leave)
        self.connect("query-tooltip", self.tooltip)
        self.connect("draw", self.draw_plot)

    def x(self, stamp):
        width = max(1, self.get_allocated_width() - 12)
        return 6 + (1 - (self.end - stamp) / TREND_WINDOW) * width

    def nearest(self, x):
        if x is None or not self.points:
            return None
        point = min(self.points, key=lambda p: abs(self.x(p["ts"]) - x))
        return point if abs(self.x(point["ts"]) - x) <= 12 else None

    def motion(self, widget, event):
        before = self.nearest(self.pointer_x)
        self.pointer_x = event.x
        if before is not self.nearest(self.pointer_x):
            self.queue_draw()
        return False

    def leave(self, *_):
        self.pointer_x = None
        self.queue_draw()
        return False

    def tooltip(self, widget, x, y, keyboard, tooltip):
        point = self.points[-1] if keyboard and self.points else self.nearest(x)
        if point is None:
            return False
        stamp = time.strftime("%H:%M:%S", time.localtime(point["ts"]))
        result = "探测失败" if point["seconds"] is None else f"{point['seconds']:.2f} 秒"
        tip = f"{SERVICE_NAMES[self.service]}   {stamp}\n{result}"
        if point.get("node"):
            tip += "  ·  " + point["node"]
        tooltip.set_text(tip)
        return True

    def draw_plot(self, widget, cr):
        if not self.points:
            return False
        width, height = self.get_allocated_width(), self.get_allocated_height()
        top, bottom = 5, height - 10
        if bottom <= top or width <= 12:
            return False
        ctx = self.get_style_context()
        _, ink = ctx.lookup_color("route_trend_" + self.service)
        _, grid = ctx.lookup_color("route_secondary")
        _, warning = ctx.lookup_color("route_warning")

        def dot(x, y, radius):
            cr.new_sub_path()
            cr.arc(x, y, radius, 0, 2 * math.pi)
            cr.fill()

        def draw_run(run):
            if not run:
                return
            cr.set_source_rgb(ink.red, ink.green, ink.blue)
            if len(run) == 1:
                dot(*run[0], 1.9)
                return
            cr.move_to(*run[0])
            for x, y in run[1:]:
                cr.line_to(x, y)
            line = cr.copy_path()
            cr.line_to(run[-1][0], bottom)
            cr.line_to(run[0][0], bottom)
            cr.close_path()
            cr.set_source(fill)
            cr.fill()
            cr.append_path(line)
            cr.set_source_rgb(ink.red, ink.green, ink.blue)
            cr.set_line_width(1.8)
            cr.stroke()

        def y_of(point):
            return bottom - (bottom - top) * point["seconds"] / self.upper

        fill = cairo.LinearGradient(0, top, 0, bottom)
        fill.add_color_stop_rgba(0, ink.red, ink.green, ink.blue, .20)
        fill.add_color_stop_rgba(1, ink.red, ink.green, ink.blue, .025)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_source_rgba(grid.red, grid.green, grid.blue, .18)
        cr.set_line_width(1)
        cr.set_dash([2, 4])
        for y in (top, (top + bottom) / 2, bottom):
            cr.move_to(6, int(y) + .5)
            cr.line_to(width - 6, int(y) + .5)
        cr.stroke()
        cr.set_dash([])
        run = []
        prev = None
        for point in self.points:
            x = self.x(point["ts"])
            if (point["seconds"] is None or prev is not None and
                    (point.get("node") != prev.get("node") or point["ts"] - prev["ts"] > MAX_LINE_GAP)):
                draw_run(run)
                run = []
            if point["seconds"] is None:
                y = bottom + 5
                cr.set_source_rgb(warning.red, warning.green, warning.blue)
                cr.set_line_width(1.5)
                cr.move_to(x, y - 2.6)
                cr.line_to(x + 2.6, y)
                cr.line_to(x, y + 2.6)
                cr.line_to(x - 2.6, y)
                cr.close_path()
                cr.stroke()
            else:
                run.append((x, y_of(point)))
            prev = point
        draw_run(run)

        hover = self.nearest(self.pointer_x)
        point = hover or self.points[-1]
        x = self.x(point["ts"])
        if hover is not None:
            cr.set_source_rgba(grid.red, grid.green, grid.blue, .4)
            cr.set_line_width(1)
            cr.move_to(x, top)
            cr.line_to(x, bottom)
            cr.stroke()
        if point["seconds"] is not None:
            y = y_of(point)
            cr.set_source_rgba(ink.red, ink.green, ink.blue, .17)
            dot(x, y, 5)
            cr.set_source_rgb(ink.red, ink.green, ink.blue)
            dot(x, y, 2.6)
        return False


class TrendTile(Gtk.Box):
    def __init__(self, key, logo):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        style(self, "trend-tile")
        style(self, "trend-" + key)
        self.info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.pack_start(self.info, False, False, 0)
        head = Gtk.Box(spacing=6)
        head.pack_start(Gtk.Image.new_from_pixbuf(logo), False, False, 0)
        head.pack_start(text(SERVICE_NAMES[key], "trend-service"), False, False, 0)
        self.stamp = text("", "trend-stamp")
        head.pack_end(self.stamp, False, False, 0)
        self.info.pack_start(head, False, False, 0)
        reading = Gtk.Box(spacing=4)
        self.value = text("", "trend-reading")
        self.unit = text("", "trend-unit")
        reading.set_size_request(-1, 35)
        reading.set_tooltip_text("最近一次主线复核中，两个入口的最慢响应耗时。")
        for label in (self.value, self.unit):
            label.set_valign(Gtk.Align.BASELINE)
            reading.pack_start(label, False, False, 0)
        self.info.pack_start(reading, False, False, 0)
        self.plot = TrendPlot(key)
        self.pack_start(self.plot, True, True, 0)

    def update(self, points, now, upper):
        latest = points[-1] if points else None
        seconds = latest["seconds"] if latest else None
        stamp = time.strftime("%H:%M", time.localtime(latest["ts"])) if latest else ""
        self.stamp.set_text(stamp)
        self.stamp.set_tooltip_text("最近复核 " + stamp if stamp else None)
        ctx = self.value.get_style_context()
        if seconds is None:
            ctx.add_class("trend-missing")
            value = "探测失败" if latest else "暂无复核"
        else:
            ctx.remove_class("trend-missing")
            value = f"{seconds:.2f}"
        if latest and seconds is None:
            ctx.add_class("trend-failed")
        else:
            ctx.remove_class("trend-failed")
        self.value.set_text(value)
        self.unit.set_text("秒" if seconds is not None else "")
        self.plot.points, self.plot.end, self.plot.upper = points, now, upper
        self.plot.queue_draw()


class ResponseTrend(Gtk.Box):
    def __init__(self, icons):
        super().__init__(spacing=10, homogeneous=True)
        self.tiles = {}
        for key, preset in PRESETS.items():
            tile = TrendTile(key, icons(preset, 19))
            self.tiles[key] = tile
            self.pack_start(tile, True, True, 0)

    def set_wide(self, wide):
        self.set_orientation(Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL)
        for tile in self.tiles.values():
            tile.set_orientation(Gtk.Orientation.VERTICAL if wide else Gtk.Orientation.HORIZONTAL)
            tile.info.set_size_request(-1 if wide else 146, -1)

    def update(self, reports, now):
        series = {key: trend_samples(reports.get(key, {}), now) for key in self.tiles}
        values = [p["seconds"] for points in series.values() for p in points]
        upper = max(1, math.ceil(max((v for v in values if v is not None), default=1)))
        for key, points in series.items():
            self.tiles[key].update(points, now, upper)
        return len(values), values.count(None), upper


class HomeView:
    def __init__(self, open_service, navigate, icons):
        self.page, body = page("首页")
        self.client_notice = style(Gtk.Box(spacing=10), "route-warning")
        self.client_notice_text = text("")
        self.client_notice.pack_start(self.client_notice_text, True, True, 0)
        fix_btn = button("前往处理", lambda *_: navigate("proxy"))
        fix_btn.set_valign(Gtk.Align.CENTER)
        self.client_notice.pack_end(fix_btn, False, False, 0)
        self.client_notice.show_all()
        self.client_notice.set_no_show_all(True)
        self.client_notice.set_visible(False)
        body.pack_start(self.client_notice, False, False, 0)
        self.services = Gtk.Box(spacing=12)
        self.services.set_homogeneous(True)
        body.pack_start(self.services, False, False, 0)
        self.fields = {}
        for key, preset in PRESETS.items():
            panel = card()
            top = Gtk.Box(spacing=9)
            top.pack_start(Gtk.Image.new_from_pixbuf(icons(preset, 29)),False,False,0)
            top.pack_start(text(preset.title, "route-title"),True,True,0)
            action = button("线路",lambda _, k=key: open_service(k))
            action.get_accessible().set_name(preset.title + " 线路")
            top.pack_end(action,False,False,0)
            panel.pack_start(top,False,False,0)
            primary = value_label("home-primary")
            backup = value_label("route-muted")
            stamp = text("", "route-kicker")
            for title, value in (("上次确认的主线", primary), ("最近复核的备线", backup)):
                section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=4)
                section.pack_start(text(title,"route-kicker"),False,False,0)
                section.pack_start(value,False,False,0)
                panel.pack_start(section,False,False,0)
            panel.pack_end(stamp,False,False,0)
            self.services.pack_start(panel,True,True,0)
            self.fields[key] = primary, backup, stamp
        self.tools = Gtk.Box(spacing=12)
        self.tools.set_homogeneous(True)
        body.pack_start(self.tools,False,False,0)
        self.source = text("", "route-muted")
        self.automation = text("", "route-muted")
        for title, value, target in (("订阅来源",self.source,"sources"),("后台优选",self.automation,"settings")):
            panel = card()
            line = Gtk.Box(spacing=8)
            line.pack_start(text(title,"route-title"),True,True,0)
            line.pack_end(button("管理" if target=="sources" else "设置",
                                 lambda _, t=target:navigate(t)),False,False,0)
            panel.pack_start(line,False,False,0)
            panel.pack_start(value,False,False,0)
            self.tools.pack_start(panel,True,True,0)
        box = card()
        header = Gtk.Box(spacing=12)
        header.pack_start(text("主线响应趋势","route-title"),True,True,0)
        self.trend_status = text("", "route-kicker")
        header.pack_end(self.trend_status, False, False, 0)
        box.pack_start(header, False, False, 0)
        self.trend = ResponseTrend(icons)
        self.trend.show_all()
        self.trend.set_no_show_all(True)
        box.pack_start(self.trend, False, False, 0)
        self.trend_scale = text("", "route-kicker")
        box.pack_start(self.trend_scale, False, False, 0)
        body.pack_start(box,False,False,0)

    def set_wide(self, wide):
        direction = Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL
        self.services.set_orientation(direction)
        self.tools.set_orientation(direction)
        self.trend.set_wide(wide)

    def sync(self, reports, source, scheduled, automatic, job):
        now = time.time()
        for key, report in reports.items():
            primary, backup, stamp = self.fields[key]
            primary.set_text(report.get("current") or "等待检测")
            primary.set_tooltip_text(report.get("current"))
            checked = report.get("checked", 0)
            spare = report.get("standby") if now - checked <= PAIR_GAP_SECONDS else None
            backup.set_text(spare or "待复核")
            backup.set_tooltip_text(spare)
            when = time.strftime("%m-%d %H:%M", time.localtime(checked)) if checked else "—"
            stamp.set_text("上次检测　" + when)
        count, failures, upper = self.trend.update(reports, now)
        self.trend.set_visible(bool(count))
        self.trend_status.set_text(f"近 1 小时  ·  {count} 次复核" if count else "近 1 小时")
        if count:
            notes = []
            if count > failures:
                notes.append(f"0–{upper} 秒")
            if failures:
                notes.append(f"◇  {failures} 次探测失败")
            scale = "     ".join(notes)
        else:
            scale = "暂无复核记录"
        self.trend_scale.set_text(scale)
        self.trend_scale.set_tooltip_text("三项服务使用相同的响应时间刻度。" if count > failures else None)
        self.source.set_text(source)
        status = "定时检测已开启" if scheduled else "手动检测"
        status += " · " + ("允许自动换线" if automatic else "仅检测")
        if job and job.get("preset") in PRESETS:
            status += "\n正在检测 " + PRESETS[job["preset"]].title
        self.automation.set_text(status)

    def set_client_issues(self, issues):
        if not issues:
            self.client_notice.set_visible(False)
            return
        labels = "、".join(item["label"] for item in issues)
        self.client_notice_text.set_text(f"检测到运行中的桌面客户端未走当前 Ferry 代理：{labels}")
        self.client_notice.set_visible(True)
