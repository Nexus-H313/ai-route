"""Full-window Claude route details with one scroll area for each visible scope."""
from datetime import datetime
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GLib, Pango


def styled(widget, name):
    widget.get_style_context().add_class(name)
    return widget


def text(value, style=None):
    widget = Gtk.Label(label=str(value), xalign=0)
    widget.set_line_wrap(True)
    widget.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    widget.set_max_width_chars(85)
    return styled(widget, style) if style else widget


def stamp(result):
    t = result.get("checked")
    return datetime.fromtimestamp(t).strftime("%m-%d %H:%M") if isinstance(t, (int,float)) and t else ""


class ClaudeDetailPage(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14, border_width=22)
        self.node = None
        self.snapshot = None
        self.scope = "route"
        title_bar = Gtk.Box(spacing=16)
        title_bar.pack_start(text("claude 环境检测","route-page-title"), True,True,0)
        self.pack_start(title_bar,False,False,0)
        switcher = styled(Gtk.Box(spacing=3), "route-targets")
        self.buttons = {}
        first = None
        for key, name in (("route","所选线路"),("desktop","桌面网络对照"),("browser","本机浏览器")):
            button = Gtk.RadioButton.new_with_label_from_widget(first,name)
            first = first or button
            button.set_mode(False)
            button.connect("toggled",self.change_scope,key)
            switcher.pack_start(button,False,False,0)
            self.buttons[key] = button
        switcher.set_halign(Gtk.Align.START)
        self.pack_start(switcher,False,False,0)
        self.warning = text("","route-warning")
        self.warning.set_no_show_all(True)
        self.pack_start(self.warning,False,False,0)
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER,Gtk.PolicyType.AUTOMATIC)
        self.pack_start(self.scroll,True,True,0)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=14)
        self.scroll.add(self.body)
        self.pair = None
        self._layout_source = 0
        self.connect("size-allocate",self.layout_pair)
        self.connect("map",self.layout_pair)
        self.connect("destroy",self.cancel_layout)
        self.data = {}
        self.show_all()

    def change_scope(self, button, key):
        if button.get_active() and self.scope != key:
            self.scope=key
            self.render(False)

    def layout_pair(self, *_):
        if self.pair is None or self._layout_source:
            return
        self._layout_source = GLib.idle_add(self.apply_layout)

    def apply_layout(self):
        self._layout_source = 0
        if self.pair is not None:
            wide = self.get_allocated_width() >= 920
            orientation = Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL
            if self.pair.get_orientation() != orientation:
                self.pair.set_orientation(orientation)
            if self.pair.get_homogeneous() != wide:
                self.pair.set_homogeneous(wide)
        return GLib.SOURCE_REMOVE

    def cancel_layout(self, *_):
        if self._layout_source:
            GLib.source_remove(self._layout_source)
            self._layout_source = 0

    def update_results(self,node,report):
        data = report.get("claude_checks") or {}
        records = {key:record or {} for key,record in (
            ("trace",data.get("routes",{}).get(node)),
            ("route",data.get("route_pages",{}).get(node)),
            ("desktop",data.get("browser_network")),
            ("browser",data.get("browser")))}
        snapshot = (node,records,data.get("issue"))
        if snapshot == self.snapshot:
            return
        same = self.node==node
        self.node, self.data, self.snapshot = node, records, snapshot
        issue = data.get("issue") or ""
        self.warning.set_text(issue)
        self.warning.set_visible(bool(issue))
        if not same and self.scope != "route":
            self.buttons["route"].set_active(True)
        else:
            self.render(same)

    def render(self,preserve):
        if not self.data:
            return
        adj=self.scroll.get_vadjustment()
        offset=adj.get_value() if preserve else 0
        self.pair = None
        for child in self.body.get_children():
            child.destroy()
        record=self.data[self.scope]
        fields={item['label']:item['value'] for item in record.get("items",[]) if 'label' in item and 'value' in item}
        metrics=Gtk.Box(spacing=10,homogeneous=True)
        self.body.pack_start(metrics,False,False,0)
        def metric(caption,value,symbol,detail=None):
            card=styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=6,border_width=0),"route-card")
            inner=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=6,border_width=14)
            card.add(inner)
            heading = Gtk.Box(spacing=8)
            glyph = styled(Gtk.Image.new_from_icon_name(symbol,Gtk.IconSize.MENU),"route-icon-tile")
            glyph.set_valign(Gtk.Align.CENTER)
            heading.pack_start(glyph,False,False,0)
            heading.pack_start(text(caption,"route-kicker"),False,False,0)
            inner.pack_start(heading,False,False,0)
            number = text(value,"route-number")
            number.set_selectable(True)
            inner.pack_start(number,False,False,0)
            if detail: inner.pack_start(text(detail,"route-kicker"),False,False,0)
            metrics.pack_start(card,True,True,0)
        score=record.get("score")
        score_text=f"{score}/100" if score is not None else "待检测" if not record else "未取得"
        if self.scope=="browser":
            metric("浏览器环境风险参考分", score_text,"security-high-symbolic",stamp(record))
            metric("已取得分项",f"{len(fields)} / 12" if record else "待检测","view-list-symbolic")
        else:
            metric("出口信任参考分",score_text,"security-high-symbolic",stamp(record))
            metric("DNS",fields.get("DNS 泄露检测","待检测" if not record else "未取得"),"network-server-symbolic")
            metric("WebRTC",fields.get("WebRTC UDP 泄露检测","待检测" if not record else "未取得"),"network-transmit-receive-symbolic")
        excluded = {"DNS 泄露检测","WebRTC UDP 泄露检测"}
        if self.scope=='route':
            identity = {"地区","城市","IP 属性","ASN","运营商"}
            self.pair = Gtk.Box(spacing=12)
            self.layout_pair(self,self.get_allocation())
            self.body.pack_start(self.pair,False,False,0)
            self.section("线路出口", self.data['trace'], set(), self.pair)
            self.section("出口属性",record,fields.keys()-identity,self.pair,with_note=False)
            excluded |= identity
        title={'route':'网络属性','desktop':'桌面默认网络','browser':'浏览器环境分项'}[self.scope]
        if self.scope != "route" or fields.keys()-excluded:
            self.section(title,record,excluded,self.body)
        self.body.show_all()
        if offset:
            GLib.idle_add(lambda: adj.set_value(offset) or False)
        else:
            adj.set_value(0)

    def section(self, name, record, skip, parent, with_note=True):
        card=styled(Gtk.Box(orientation=Gtk.Orientation.VERTICAL),"route-card")
        card.set_valign(Gtk.Align.START)
        parent.pack_start(card,parent is self.pair,True,0)
        head=styled(Gtk.Box(spacing=10),"route-section-head")
        head.pack_start(text(name,"route-title"),True,True,0)
        labels={'ok':'已取得结果','partial':'部分完成','unavailable':'暂不可用','rate-limited':'暂时限流'}
        head.pack_end(text(' · '.join(v for v in (labels.get(record.get("status"),""),stamp(record)) if v),"route-kicker"),False,False,0)
        card.pack_start(head,False,False,0)
        if not record:
            card.pack_start(text("暂无该项记录，可点右上角「重新检测」获取。","route-note"), False,False,0)
            return
        if record.get("status")!="ok" and record.get("summary"):
            card.pack_start(text(record["summary"],"route-note"),False,False,0)
        rows=[r for r in record.get("items",[]) if r.get('label') and r['label'] not in skip]
        column=Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        for i,r in enumerate(rows):
            line=Gtk.Box(spacing=20)
            line.set_margin_start(15);line.set_margin_end(15);line.set_margin_top(8);line.set_margin_bottom(8)
            cap=text(r['label'],'route-muted')
            cap.set_width_chars(15)
            cap.set_max_width_chars(20)
            column.add_widget(cap)
            val=text(r.get('value','—'));val.set_selectable(True)
            line.pack_start(cap,False,False,0);line.pack_start(val,True,True,0)
            card.pack_start(line,False,False,0)
            if i+1<len(rows):card.pack_start(Gtk.Separator(),False,False,0)
        if with_note and record.get('note'):
            card.pack_start(text(record['note'],'route-note'),False,False,0)
