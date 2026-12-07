"""Keep the GNOME / KDE desktop and user-session proxy in sync with Ferry."""
from contextlib import contextmanager
import fcntl
import json
import os
import shutil
import subprocess
import sys

from gi.repository import Gio, GLib

import subscription
from control import ControlError

BACKUP = "desktop-proxy.json"
PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
KDE_BYPASS = "localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"


def target():
    values = {"mode":"manual", "http/use-authentication":False}
    port = subscription.proxy_port()
    for proto in ("http","https","ftp","socks"):
        values[proto + "/host"] = "127.0.0.1"
        values[proto + "/port"] = port
    return values


def kde_target():
    port = subscription.proxy_port()
    http_addr = f"http://127.0.0.1:{port}"
    return {
        "ProxyType": "1",
        "httpProxy": http_addr,
        "httpsProxy": http_addr,
        "ftpProxy": http_addr,
        "socksProxy": f"socks://127.0.0.1:{port}",
        "NoProxyFor": KDE_BYPASS,
    }


def kde_tools():
    for suffix in ("6", "5"):
        reader = shutil.which(f"kreadconfig{suffix}")
        writer = shutil.which(f"kwriteconfig{suffix}")
        if reader and writer:
            return reader, writer
    return None, None


class KdeDesktop:
    """KDE Plasma proxy backend backed by kioslaverc via kreadconfig/kwriteconfig."""

    def __init__(self, reader=None, writer=None):
        found_reader, found_writer = kde_tools()
        self.reader = reader or found_reader
        self.writer = writer or found_writer
        if not self.reader or not self.writer:
            raise ControlError("当前 KDE 环境缺少 kreadconfig / kwriteconfig 工具。")

    def read(self, names, *, user=False):
        values = {}
        for key in names:
            try:
                res = subprocess.run(
                    [self.reader, "--file", "kioslaverc", "--group", "Proxy Settings", "--key", key],
                    check=True, capture_output=True, text=True, timeout=4,
                )
            except (OSError, subprocess.SubprocessError) as err:
                raise ControlError("无法读取 KDE 系统代理设置。") from err
            values[key] = res.stdout.strip()
        return values

    def apply(self, values):
        for key, value in values.items():
            args = [self.writer, "--file", "kioslaverc", "--group", "Proxy Settings", "--key", key]
            if value is None:
                args.append("--delete")
            else:
                args.append(str(value))
            try:
                subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=4)
            except (OSError, subprocess.SubprocessError) as err:
                raise ControlError("无法写入 KDE 系统代理设置。") from err
        dbus_send = shutil.which("dbus-send")
        if dbus_send:
            try:
                subprocess.run(
                    [dbus_send, "--type=signal", "/KIO/Scheduler",
                     "org.kde.KIO.Scheduler.reparseSlaveConfiguration", "string:"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
                )
            except (OSError, subprocess.SubprocessError):
                pass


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
    if saved.get("backend") == "kde":
        return "on" if KdeDesktop().read(saved["applied"]) == saved["applied"] else "external"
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


def kde_session():
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    tokens = [part.strip().lower() for part in desktop.split(":") if part.strip()]
    if not any(tok in ("kde", "plasma") for tok in tokens):
        return False
    reader, writer = kde_tools()
    return bool(reader and writer)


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


def _sync_desktop_launchers():
    """Keep Antigravity .desktop launchers in sync even if ferry-launcher-sync.path was not yet started."""
    try:
        import desktop_client
        desktop_client.sync()
    except Exception:
        pass


def claim(*, refresh_environment=True):
    use_gnome = gnome_session()
    use_kde = (not use_gnome) and kde_session()
    if not use_gnome and not use_kde:
        return ""
    with desktop_lock():
        if subscription.stopped() or not subscription.enabled():
            return ""
        if use_kde:
            desk = KdeDesktop()
            desired = kde_target()
            saved = backup()
            owned = (saved is not None and saved.get("backend") == "kde"
                     and saved["applied"] == desired)
            current = desk.read(desired)
            if owned and current == desired and not refresh_environment:
                return "系统代理已由 Ferry 接管。"
            subscription.wait_ready()
            if not owned:
                subscription.write_private(BACKUP, {"backend": "kde", "applied": desired})
            if current != desired:
                desk.apply(desired)
                if desk.read(desired) != desired:
                    raise ControlError("KDE 桌面未确认系统代理变更。")
            session_environment(f"http://127.0.0.1:{subscription.proxy_port()}")
            _sync_desktop_launchers()
            return "系统代理已由 Ferry 接管。"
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
        _sync_desktop_launchers()
    return "系统代理已由 Ferry 接管。"


def direct(*, force=False):
    with desktop_lock():
        saved = backup()
        is_kde = (saved is not None and saved.get("backend") == "kde") or (saved is None and force and kde_session())
        if is_kde:
            desk = KdeDesktop()
            desk.apply({"ProxyType": "0"})
            if desk.read(["ProxyType"])["ProxyType"] != "0":
                raise ControlError("KDE 桌面尚未切换为直连。")
            session_environment("")
            (subscription.directory() / BACKUP).unlink(missing_ok=True)
            _sync_desktop_launchers()
            return "系统代理已关闭，使用原始网络。"
        if not saved and not (force and gnome_session()):
            return ""
        desk = Desktop()
        desk.apply({"mode": "none"})
        if desk.read(["mode"])["mode"] != "none":
            raise ControlError("桌面尚未切换为直连。")
        session_environment("")
        (subscription.directory() / BACKUP).unlink(missing_ok=True)
        _sync_desktop_launchers()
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
