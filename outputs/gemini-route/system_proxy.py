"""Keep the GNOME desktop and user-session proxy in sync with Ferry."""
from contextlib import contextmanager
import fcntl
import json
import os
import subprocess
import sys

from gi.repository import Gio, GLib

import subscription
from control import ControlError

BACKUP = "desktop-proxy.json"
PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


def target():
    values = {"mode":"manual", "http/use-authentication":False}
    port = subscription.proxy_port()
    for proto in ("http","https","ftp","socks"):
        values[proto + "/host"] = "127.0.0.1"
        values[proto + "/port"] = port
    return values


class Desktop:
    def __init__(self, backend=None):
        schemas = Gio.SettingsSchemaSource.get_default()
        schema = schemas.lookup("org.gnome.system.proxy", True) if schemas else None
        if not schema:
            raise ControlError("当前环境缺少 GNOME 系统代理设置。")
        self.root = Gio.Settings.new_full(schema, backend, None)
        self.root.delay()
        self.children = {key:self.root.get_child(key) for key in ("http","https","ftp","socks")}

    def key(self, path):
        child, _, key = path.rpartition("/")
        return (self.children[child] if child else self.root), key

    def read(self, names, *, user=False):
        values = {}
        for path in names:
            settings, key = self.key(path)
            v = settings.get_user_value(key) if user else settings.get_value(key)
            values[path] = v.unpack() if v is not None else None
        return values

    def apply(self, values):
        try:
            for path, value in values.items():
                settings, key = self.key(path)
                if not settings.is_writable(key):
                    raise ControlError("桌面策略禁止修改系统代理设置。")
                if value is None:
                    settings.reset(key)
                else:
                    kind = settings.get_value(key).get_type_string()
                    if not settings.set_value(key, GLib.Variant(kind, value)):
                        raise ControlError("桌面未接受系统代理设置。")
            self.root.apply()
            Gio.Settings.sync()
        finally:
            self.root.revert()


def backup():
    try:
        saved = json.loads((subscription.directory() / BACKUP).read_text())
    except FileNotFoundError:
        return None
    # Older versions also saved the previous desktop proxy here.
    if not isinstance(saved, dict) or not isinstance(saved.get("applied"), dict):
        raise ControlError("系统代理状态记录无法读取。")
    return saved


def status():
    saved = backup()
    if not saved:
        return "off"
    return "on" if Desktop().read(saved["applied"]) == saved["applied"] else "external"


def gnome_session():
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    if desktop:
        return "gnome" in desktop.lower().split(":")
    # The user service manager can start before GNOME imports its environment.
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                         "NameHasOwner", GLib.Variant("(s)", ("org.gnome.Shell",)), None,
                         Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]


@contextmanager
def desktop_lock():
    with (subscription.private_dir(subscription.directory()) / "desktop.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def session_environment(address):
    # D-Bus activation cannot unset variables. Empty proxy values select direct access.
    try:
        subprocess.run(["dbus-update-activation-environment", "--systemd",
                        *(f"{key}={address}" for key in PROXY_ENV)], check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except (OSError, subprocess.SubprocessError) as err:
        raise ControlError("用户会话的代理环境未能同步。") from err


def claim(*, refresh_environment=True):
    if not gnome_session():
        return ""
    with desktop_lock():
        if subscription.stopped() or not subscription.enabled():
            return ""
        desk = Desktop()
        desired = target()
        saved = backup()
        owned = saved is not None and saved["applied"] == desired
        current = desk.read(desired)
        if owned and current == desired and not refresh_environment:
            return "系统代理已由 Ferry 接管。"
        subscription.wait_ready()
        if not owned:
            subscription.write_private(BACKUP, {"applied": desired})
        if current != desired:
            desk.apply(desired)
            if desk.read(desired) != desired:
                raise ControlError("桌面未确认系统代理变更。")
        session_environment(f"http://127.0.0.1:{desired['http/port']}")
    return "系统代理已由 Ferry 接管。"


def direct(*, force=False):
    with desktop_lock():
        if not backup() and not (force and gnome_session()):
            return ""
        desk = Desktop()
        desk.apply({"mode": "none"})
        if desk.read(["mode"])["mode"] != "none":
            raise ControlError("桌面尚未切换为直连。")
        session_environment("")
        (subscription.directory() / BACKUP).unlink(missing_ok=True)
    return "系统代理已关闭，使用原始网络。"


def watch():
    # This process lives with the proxy unit, including while the desktop window is hidden.
    refresh = True
    last_error = None
    pending_uplink = None
    pending_ticks = 0

    def check_uplink():
        nonlocal pending_uplink, pending_ticks
        recorded = subscription.saved_uplink()
        if not recorded:
            pending_uplink = None
            pending_ticks = 0
            return
        live = subscription.current_uplink()
        if live == recorded:
            pending_uplink = None
            pending_ticks = 0
            return
        if live == pending_uplink:
            pending_ticks += 1
        else:
            pending_uplink = live
            pending_ticks = 1
        if pending_ticks >= 2:
            subscription.reconcile_uplink()
            pending_uplink = None
            pending_ticks = 0

    def reconcile():
        nonlocal refresh, last_error
        try:
            check_uplink()
        except (ControlError, OSError, ValueError) as err:
            message = str(err)
            if message != last_error:
                print(f"出口网卡同步失败：{message}", file=sys.stderr, flush=True)
            last_error = message
        try:
            if claim(refresh_environment=refresh):
                refresh = False
            last_error = None
        except (ControlError, OSError, ValueError, GLib.Error) as err:
            message = str(err)
            if message != last_error:
                print(f"系统代理同步失败：{message}", file=sys.stderr, flush=True)
            last_error = message
            refresh = True
        return GLib.SOURCE_CONTINUE

    reconcile()
    GLib.timeout_add_seconds(2, reconcile)
    GLib.MainLoop().run()


if __name__ == "__main__":
    watch()
