"""Read-only service dashboard. Each card opens the existing route controls."""
import math
import time
from gi.repository import Gtk, Pango

from management_view import button, card, page, style, text
from targets import PRESETS
from ranking import PAIR_GAP_SECONDS


def value_label(css):
    label = text("", css)
    label.set_line_wrap(False)
    label.set_ellipsize(Pango.EllipsizeMode.END)
    label.set_width_chars(8)
    return label


COLORS = {"gemini": "#417bdd", "claude": "#c56946", "openai": "#29866e"}


class ResponseTrend(Gtk.DrawingArea):
    def __init__(self):
        super().__init__()
        self.series = {}
        self.set_size_request(-1, 112)
        self.connect("draw", self.draw_trend)
        self.get_accessible().set_name("最近一小时主线响应耗时")
        self.set_tooltip_text("每个点取主线该次复核两个入口的最慢耗时。叉号表示至少一次探测失败。")

    def update(self, reports, now):
        series = {}
        for key, report in reports.items():
            points = report.get("trend", [])
            series[key] = [p for p in points if 0 <= now - p["ts"] <= 3600]
        self.series = series
        self.queue_draw()
        return sum(map(len,series.values()))

    def draw_trend(self, widget, cr):
        width, height = self.get_allocated_width(), self.get_allocated_height()
        left, right, top, bottom = 46, width - 8, 9, height - 23
        if right <= left or bottom <= top:
            return False
        values = [p["seconds"] for points in self.series.values() for p in points if p["seconds"] is not None]
        upper = max(2, math.ceil(max(values, default=1)/2)*2)
        ctx = self.get_style_context()
        _, ink = ctx.lookup_color("route_secondary")
        _, line = ctx.lookup_color("route_line")
        cr.set_font_size(10)
        for fraction in (0, .5, 1):
            y = bottom - fraction*(bottom-top)
            cr.set_source_rgb(line.red,line.green,line.blue)
            cr.set_line_width(1)
            cr.move_to(left,y); cr.line_to(right,y); cr.stroke()
            cr.set_source_rgb(ink.red,ink.green,ink.blue)
            cr.move_to(2,y+4); cr.show_text(f"{upper*fraction:g} s")
        now = time.time()
        for offset in (0,1800,3600):
            x = right - offset/3600*(right-left)
            cr.move_to(max(left,min(right-31,x-12)),height-4)
            cr.show_text(time.strftime("%H:%M",time.localtime(now-offset)))
        for key, points in self.series.items():
            color = COLORS[key].lstrip("#")
            cr.set_source_rgb(*(int(color[i:i+2],16)/255 for i in (0,2,4)))
            prev = None
            cr.set_line_width(2)
            for pt in points:
                x = max(left,min(right, right-(now-pt["ts"])/3600*(right-left)))
                if pt["seconds"] is None:
                    for delta in (-3,3):
                        cr.move_to(x-3,top+4+delta);cr.line_to(x+3,top+4-delta);cr.stroke()
                    prev = None
                    continue
                y = bottom - pt["seconds"]/upper*(bottom-top)
                if prev and pt["ts"]-prev[2] <= 900 and pt.get("node")==prev[3]:
                    cr.move_to(prev[0],prev[1]);cr.line_to(x,y);cr.stroke()
                cr.arc(x,y,2.7,0,2*math.pi);cr.fill()
                prev = (x,y,pt["ts"],pt.get("node"))
        return False


class HomeView:
    def __init__(self, open_service, navigate, icons):
        self.page, body = page("首页")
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
        for key, preset in PRESETS.items():
            legend = Gtk.Label()
            legend.set_markup(f'<span foreground="{COLORS[key]}">●</span> {preset.title}')
            header.pack_start(legend,False,False,0)
        box.pack_start(header,False,False,0)
        self.trend = ResponseTrend()
        self.trend.set_no_show_all(True)
        box.pack_start(self.trend,False,False,0)
        self.trend_status = text("", "route-kicker")
        box.pack_start(self.trend_status,False,False,0)
        body.pack_start(box,False,False,0)
        history = card()
        history.pack_start(text("最近换线", "route-title"),False,False,0)
        self.change = text("", "route-muted")
        history.pack_start(self.change,False,False,0)
        body.pack_start(history,False,False,0)

    def set_wide(self, wide):
        direction = Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL
        self.services.set_orientation(direction)
        self.tools.set_orientation(direction)

    def sync(self, reports, source, scheduled, automatic, job, active):
        now = time.time()
        latest = None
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
            change = report.get("last_change")
            if change and (not latest or change["ts"] > latest[1]["ts"]):
                latest = key, change
        count = self.trend.update(reports,now)
        self.trend.set_visible(bool(count))
        self.trend_status.set_text(f"最近 1 小时 · {count} 次复核 · × 表示探测失败" if count else
                                   "最近 1 小时暂无趋势记录。下一次线路复核后开始显示。")
        self.source.set_text(source)
        status = "定时检测已开启" if scheduled else "手动检测"
        status += " · " + ("允许自动换线" if automatic else "仅检测")
        if job and job.get("preset") in PRESETS:
            status += "\n正在检测 " + PRESETS[job["preset"]].title
        elif scheduled and not active:
            status += " · Clash 按当前目标选线"
        self.automation.set_text(status)
        if latest:
            key, event = latest
            stamp = time.strftime("%m-%d %H:%M",time.localtime(event["ts"]))
            info = f"{stamp}　{PRESETS[key].title}　{event.get('old','—')} → {event.get('new','—')}"
            self.change.set_text(info + "\n" + (event.get("reason") or event.get("by","")))
        else:
            self.change.set_text("尚无换线记录")
