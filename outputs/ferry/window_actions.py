"""Asynchronous action handlers for the Ferry GTK window."""
from pathlib import Path
import socket
import subprocess
import threading
import time

from gi.repository import Gio, GLib, Gtk

import desktop_client
import route_tool
import subscription
import system_proxy
from ui_widgets import clock


class WindowActionsMixin:
    """Subscription, core, desktop proxy, settings and power operations."""

    def open_subscription(self, *_):
        self.navigate("sources")

    def refresh_management(self):
        page = self.stack.get_visible_child_name()
        if page not in ("sources", "proxy", "home"):
            return
        path = subscription.directory() / "source.json"
        try:
            st = path.stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = None
        minute = int(time.time() // 60)
        if not self.management.toggling and (not isinstance(self.source_stamp, tuple) or self.source_stamp[:2] != (stamp, minute)):
            doc = subscription.load()
            try:
                active_follow = subscription.general_follow()
            except Exception:
                active_follow = ""
            view_sig = (
                stamp,
                active_follow,
                tuple((s["id"], subscription.source_enabled(s)) for s in doc.get("sources", [])),
                tuple(sorted(doc.get("excluded", {}).items())),
                tuple(sorted(doc.get("all_unavailable", {}).items())),
            )
            if not isinstance(self.source_stamp, tuple) or self.source_stamp[2] != view_sig:
                records = []
                for src in doc.get("sources", []):
                    kind = "本地文件" if "path" in src else "订阅链接"
                    detail = f"{kind} · {len(src['nodes'])} 条线路 · 节点更新于 {clock(src['updated'])}"
                    status_note = subscription.source_status_note(doc, src)
                    if status_note:
                        detail += "\n" + status_note
                    warning = subscription.refresh_warning(src)
                    if warning:
                        detail += "\n" + warning
                    records.append((src["label"], detail, src.get("usage", {}), subscription.source_enabled(src)))
                self.management.set_sources(records)
                self.management.set_core_nodes(doc.get("nodes", []))
                self.source_id = doc.get("id")
            self.source_stamp = (stamp, minute, view_sig)
        if page == "proxy":
            engine = subscription.engine_state()["name"]
            powered = self.power_state == "running"
            ready = bool(powered and stamp and subscription.sock_path().is_socket())
            if powered and stamp and engine == "sing-box":
                try:
                    with socket.create_connection(("127.0.0.1", subscription.proxy_port()), timeout=0.1):
                        ready = True
                except OSError:
                    ready = False
            view = self.management
            try:
                desktop_state = system_proxy.status()
            except (RuntimeError, ValueError, OSError):
                desktop_state = "unavailable"
            idle = not (view.busy or view.core_busy or view.desktop_busy)
            if powered and stamp:
                status = {"on": "Ferry 已接管系统代理", "off": "等待接管系统代理",
                          "external": "正在重新接管系统代理", "unavailable": "系统代理设置暂不可用"}[desktop_state]
            elif not stamp:
                status = "请先添加订阅"
            elif self.power_state in ("failed", "stopped"):
                status = "内核已停止，系统代理清理待完成" if desktop_state == "on" else "代理已停止"
            else:
                status = {"starting": "代理正在启动", "stopping": "代理正在停止", "restarting": "内核正在自动重启"}.get(
                    self.power_state, "正在确认内核状态")
            coverage = desktop_client.network_takeover(subscription.proxy_port()) if ready else {}
            status += ("\nAI 系统接管已生效" if coverage else
                       "\nAI 系统接管等待代理启动" if not ready else "\nAI 系统接管未确认")
            view.takeover.set_sensitive(bool(ready and not view.desktop_busy and not view.core_busy and not view.busy))
            view.desktop_status.set_text(status)
            client_issues = []
            if powered and stamp and desktop_state == "on":
                try:
                    client_issues = desktop_client.audit_running_clients(subscription.proxy_port())
                except Exception:
                    client_issues = []
            view.set_client_issues(client_issues, busy=view.desktop_busy)
            doc = subscription.load() if stamp else {}
            all_nodes = subscription.all_proxy_nodes(doc) if doc else []
            try:
                current_follow = subscription.general_follow()
            except Exception:
                current_follow = "gemini"
            view.set_follow_state(
                subscription.general_follow_options(doc),
                [n["name"] for n in all_nodes],
                current_follow,
                bool(idle and ready),
            )
            view.engine_label.set_text("Mihomo" if engine == "mihomo" else engine)
            automatic = bool(stamp and route_tool.auto_core_enabled())
            status = "后台自动接管已启用" if automatic else "后台自动接管未启用"
            recovery = route_tool.read_json("core-recovery.json")
            if stamp and recovery.get("reason") and recovery.get("subscription") == self.source_id:
                status += f" · {clock(recovery['last'])} {recovery['reason']}"
            view.core_status.set_text(status)
            free = bool(powered and stamp and not view.core_busy and not view.busy)
            other = "sing-box" if engine == "mihomo" else "Mihomo"
            view.core_use.set_label("切换到 " + other)
            record = route_tool.read_json("core-compare.json")
            node = view.core_node.get_active_id()
            view.core_use.set_sensitive(bool(free and record.get("passed") and record.get("active") == engine
                                        and record.get("preset") == view.core_preset.get_active_id()
                                        and (not node or record.get("node") == node)
                                        and 0 <= time.time() - record.get("checked", 0) <= 600))
            view.core_compare.set_sensitive(free)
            view.core_restore.set_sensitive(free and engine == "sing-box")
            view.reconnect_notice.set_visible(view.core_use.get_sensitive() or view.core_restore.get_sensitive())
            view.core_preset.set_sensitive(free)
            view.core_node.set_sensitive(free)
            self.management.set_proxy(bool(stamp), ready, f"127.0.0.1:{subscription.proxy_port()}")

    def remove_subscription(self, name):
        prompt = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   text=f"移除订阅「{name}」？")
        if self.management.count == 1:
            prompt.format_secondary_text("移除最后一份订阅会停止独立代理。")
        prompt.add_button("取消", Gtk.ResponseType.CANCEL)
        prompt.add_button("移除", Gtk.ResponseType.OK)
        confirmed = prompt.run() == Gtk.ResponseType.OK
        prompt.destroy()
        if confirmed:
            self.change_source("remove", None, name)

    def change_source(self, action, url=None, name=None):
        view = self.management
        if view.busy:
            return
        refreshing = action == "refresh"
        toggling = action in ("enable", "disable")
        if refreshing:
            if name in view.refreshing or None in view.refreshing or (name is None and view.refreshing):
                return
            view.refreshing.add(name)
            view.feedback.set_text("")
        elif toggling:
            if name in view.toggling or name in view.refreshing or None in view.refreshing:
                return
            view.toggling.add(name)
            view.feedback.set_text("正在启用订阅参与选线…" if action == "enable" else "正在暂停订阅参与选线…")
        else:
            view.busy = True
            view.feedback.set_text("正在移除订阅…" if action == "remove" else "正在导入订阅…")
        view.sync_actions()
        submitted_link, submitted_name = view.link.get_text(), view.name.get_text()

        def finish(message, success):
            if success and action in ("import", "import-clash", "import-file", "import-qr"):
                if view.link.get_text() == submitted_link and view.name.get_text() == submitted_name:
                    if action == "import" and view.link.get_text().strip() == url:
                        view.link.set_text("")
                    view.name.set_text("")
            if refreshing:
                view.refreshing.discard(name)
            elif toggling:
                view.toggling.discard(name)
                if not success:
                    self.source_stamp = None
            else:
                view.busy = False
            view.sync_actions()
            view.feedback.set_text(message)
            self.refresh()
            return False

        def run():
            try:
                message = route_tool.change_source(action, url, name)
            except Exception as err:
                message = str(err) if isinstance(err, route_tool.control.ControlError) else "订阅操作未完成。"
                GLib.idle_add(finish, message, False)
            else:
                GLib.idle_add(finish, message, True)
        threading.Thread(target=run, daemon=True).start()

    def core_action(self, action):
        view = self.management
        if view.core_busy or view.busy:
            return
        preset = view.core_preset.get_active_id()
        node = view.core_node.get_active_id() or None
        view.core_busy = True
        view.core_result.set_text("正在对照检测同一条线路…" if action == "compare" else "正在切换本地代理内核…")
        self.refresh_management()

        def finish(message):
            view.core_busy = False
            view.core_result.set_text(message)
            self.refresh()
            return False

        def run():
            try:
                message = route_tool.core_operation(action, preset, node)
            except Exception as err:
                message = str(err) if isinstance(err, RuntimeError) else "内核操作未完成。"
            GLib.idle_add(finish, message)
        threading.Thread(target=run, daemon=True).start()

    def desktop_action(self, action, preset=None):
        view = self.management
        if view.desktop_busy or not action:
            return
        view.desktop_busy = True
        messages = {"restart-client":"正在带代理重启客户端…", "takeover":"正在检查 AI 接管服务…"}
        view.desktop_feedback.set_text(messages.get(action, "正在更新代理设置…"))
        self.refresh_management()

        def finish(message):
            view.desktop_busy = False
            view.desktop_feedback.set_text(message)
            self.refresh_management()
            return False

        def run():
            try:
                message = route_tool.desktop_operation(action, preset)
            except Exception as err:
                message = str(err) if isinstance(err, RuntimeError) else "无法更新系统代理或分流设置。"
            GLib.idle_add(finish, message)
        threading.Thread(target=run, daemon=True).start()

    def open_guide(self):
        guide = Path(__file__).resolve().with_name("使用说明.md")
        try:
            Gio.AppInfo.launch_default_for_uri(guide.as_uri(), None)
            self.settings_error = ""
        except GLib.Error:
            self.settings_error = f"无法打开说明。文件位置为 {guide}"
        self.refresh()

    def apply_setting(self, key, value):
        if self.power_busy and key == "scheduled":
            self.refresh()
            return
        try:
            if key == "scheduled":
                route_tool.set_scheduled(value)
            elif key == "auto_select":
                route_tool.set_paused(not value)
            else:
                route_tool.set_preference(key, value)
            self.settings_error = self.action_error = ""
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self.settings_error = self.action_error = "设置未能保存，请重试。"
        self.refresh()

    def toggle_schedule(self, toggle, *_):
        self.apply_setting("scheduled", toggle.get_active())

    def toggle_selection(self, toggle, *_):
        self.apply_setting("auto_select", toggle.get_active())

    def start_check(self, *_):
        if self.stack.get_visible_child_name() == "details" or not self.check.get_sensitive():
            return
        if not subscription.enabled() and not route_tool.control.verge_configured():
            self.open_subscription()
            return
        preset = self.target.get_active_id()
        self.submitting_scans.add(preset)
        self.action_error = ""
        self.refresh()

        def finish(error):
            self.submitting_scans.discard(preset)
            if self.target.get_active_id() == preset:
                self.action_error = error
            self.refresh()
            return False

        def submit():
            try:
                route_tool.request_full(preset)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                GLib.idle_add(finish, "未能提交全检，请重试。")
            else:
                GLib.idle_add(finish, "")
        threading.Thread(target=submit, daemon=True).start()

    def refresh_power(self, poll=False):
        unit = route_tool.power.managed_unit()
        if unit != self.power_unit:
            self.power_unit = unit
            self.power_read = None
            self.power_state = "loading" if unit else "stopped"
            poll = True
        if self.power_busy:
            return
        self.render_power()
        if not (unit and poll) or self.power_read is not None:
            return
        token = self.power_read = object()

        def finish(state):
            if token is self.power_read and self.get_application() is not None:
                self.power_read = None
                changed = state != self.power_state
                self.power_state = state
                self.render_power()
                if changed and self.get_mapped() and self.stack.get_visible_child_name() == "proxy":
                    self.refresh_management()
            return GLib.SOURCE_REMOVE

        def read():
            GLib.idle_add(finish, route_tool.power.runtime_state(unit))
        threading.Thread(target=read, daemon=True).start()

    def render_power(self):
        subject = "兼容模式检测" if self.power_unit == route_tool.power.PATH_UNIT else "代理"
        labels = {"loading": "正在读取状态…", "unknown": "重查" + subject + "状态",
                  "starting": "正在启动…", "stopping": "正在停止…",
                  "stopped": "启动" + subject, "failed": "重试启动" + subject,
                  "restarting": "重试启动" + subject, "running": "停止" + subject}
        self.power_button.set_label(labels[self.power_state])
        self.power_button.set_sensitive(self.power_state not in ("loading", "starting", "stopping"))

    def quit_ferry(self, *_):
        if self.power_error_dialog:
            self.power_error_dialog.present()
            return True
        self.quit_requested = True
        if not self.power_busy:
            cleanup_pending = (subscription.directory() / system_proxy.BACKUP).exists()
            if cleanup_pending or (route_tool.power.managed_unit()
                                   and (self.power_state != "stopped" or not subscription.stopped())):
                self.change_power(False)
            else:
                self.get_application().quit()
        return True

    def toggle_power(self, *_):
        if self.power_error_dialog:
            self.power_error_dialog.present()
            return
        if self.power_busy:
            return
        self.refresh_power()
        if self.power_unit is None:
            self.present()
            self.open_subscription()
            self.management.feedback.set_text("先添加一份订阅，再点「启动代理」。")
        elif self.power_state == "unknown":
            self.refresh_power(poll=True)
        elif self.power_state in ("stopped", "failed", "restarting", "running"):
            self.change_power(self.power_state != "running")

    def change_power(self, start):
        self.power_busy = True
        self.power_read = None  # Discard a status read started before this operation.
        self.power_button.set_label("正在启动…" if start else "正在停止…")
        self.power_button.set_sensitive(False)

        def finish(error):
            self.power_busy = False
            self.power_state = "loading" if self.power_unit else "stopped"
            self.refresh_power(poll=True)
            self.refresh()
            if error:
                dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=Gtk.MessageType.ERROR,
                                           text="代理启动未完成" if start else "代理停止未完成")
                self.power_error_dialog = dialog
                dialog.format_secondary_text(error)
                dialog.add_button("关闭", Gtk.ResponseType.CLOSE)
                dialog.add_button("重试", Gtk.ResponseType.APPLY)
                dialog.set_default_response(Gtk.ResponseType.APPLY)

                def respond(win, response):
                    self.power_error_dialog = None
                    win.destroy()
                    if response == Gtk.ResponseType.APPLY:
                        self.change_power(start)
                    else:
                        self.quit_requested = False
                dialog.connect("response", respond)
                self.present()
                dialog.show()
            elif self.quit_requested:
                if start:
                    self.change_power(False)
                else:
                    self.get_application().quit()
            return GLib.SOURCE_REMOVE

        def run():
            try:
                route_tool.power.set_running(start)
            except Exception as exc:
                GLib.idle_add(finish, str(exc) if isinstance(exc, RuntimeError) else "请检查后台服务并重试。")
            else:
                GLib.idle_add(finish, "")
        threading.Thread(target=run).start()

    def pick_route(self, *_):
        model, active = self.tree.get_selection().get_selected()
        node = model[active][0] if active is not None else None
        if node not in self.pick_rows or self.pick_busy or self.pending_target is not None:
            return
        signature = self.pick_rows[node]
        context = self.pick_context
        generation = route_tool.selection()
        self.pick_busy = True
        self.pick.set_sensitive(False)
        self.pick.set_label("正在切换…")
        self.action_error = ""
        self.refresh()

        def finish(message):
            self.pick_busy = False
            self.pick.set_label("使用所选线路")
            self.action_error = message
            self.refresh()
            self.show_detail(self.tree.get_selection())
            return False

        def run():
            try:
                route_tool.select_node(node, generation, context, signature)
                message = ""
            except (RuntimeError, ValueError, OSError) as err:
                message = str(err) if isinstance(err, route_tool.control.ControlError) else "切换未确认，请检查线路状态。"
            GLib.idle_add(finish, message)
        threading.Thread(target=run, daemon=True).start()
