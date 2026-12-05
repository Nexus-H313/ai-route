"""Manage only the GNOME proxy keys this application owns."""
import json
import os

from gi.repository import Gio, GLib

import subscription
from control import ControlError

BACKUP = "desktop-proxy.json"
OPT_OUT = "desktop-proxy-opt-out.json"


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
        data = json.loads((subscription.directory()/BACKUP).read_text())
    except FileNotFoundError:
        return None
    if not isinstance(data,dict) or set(data.get("original", {})) != set(target()) or set(data.get("applied", {})) != set(target()):
        raise ControlError("系统代理恢复记录无法读取。")
    return data


def status():
    saved = backup()
    if not saved:
        return "off"
    return "on" if Desktop().read(saved["applied"]) == saved["applied"] else "external"


def still_owned(saved, current):
    # A protocol's host and port form one endpoint. An external edit transfers
    # ownership of that endpoint, even if some individual values still match.
    applied = saved["applied"]
    owned = {}
    for protocol in ("http","https","ftp","socks"):
        keys = [key for key in applied if key.startswith(protocol + "/")]
        if all(current[key] == applied[key] for key in keys):
            owned.update({key:saved["original"][key] for key in keys})
    if len(owned) == len(applied)-1 and current["mode"] == applied["mode"]:
        owned["mode"] = saved["original"]["mode"]
    return owned


def enable():
    subscription.desktop_ready()
    desktop = Desktop()
    applied = target()
    saved = backup()
    current = desktop.read(applied)
    if saved and current == saved["applied"] == applied:
        return "系统代理已由 ai-route 接管。"
    original = desktop.read(applied, user=True)
    if saved:
        original.update(still_owned(saved,current))
    # Save before committing the single delayed GSettings transaction, including across process exits.
    subscription.write_private(BACKUP, {"original":original, "applied":applied})
    desktop.apply(applied)
    if desktop.read(applied) != applied:
        raise ControlError("桌面未确认系统代理变更。")
    return "已接管 GNOME 系统代理。"


def on_first_source():
    if "gnome" not in os.environ.get("XDG_CURRENT_DESKTOP", "").lower().split(":"):
        return ""
    if (subscription.directory() / OPT_OUT).exists() or backup():
        return ""
    if Desktop().read(["mode"])["mode"] != "none":
        return "已保留桌面现有的系统代理设置。"
    return enable()


def set_enabled(enabled):
    if enabled:
        message = enable()
        (subscription.directory() / OPT_OUT).unlink(missing_ok=True)
    else:
        message = restore()
        subscription.write_private(OPT_OUT, True)
    return message


def sync_port():
    saved = backup()
    if not saved:
        return
    applied = saved["applied"]
    desired = target()
    if applied == desired:
        return
    desktop = Desktop()
    current = desktop.read(applied)
    if current["mode"] != applied["mode"]:
        return
    owned = still_owned(saved, current)
    changes = {key: desired[key] for key in owned if key.endswith("/port") and applied[key] != desired[key]}
    if changes:
        desktop.apply(changes)
    # A previous start may have applied the new port before saving the record.
    for key in desired:
        if key.endswith("/port") and (key in changes or current[key] == desired[key]):
            applied[key] = desired[key]
    subscription.write_private(BACKUP, saved)


def restore():
    saved = backup()
    if not saved:
        return "系统代理由桌面管理。"
    desktop = Desktop()
    owned = still_owned(saved,desktop.read(saved["applied"]))
    desktop.apply(owned)
    if desktop.read(owned, user=True) != owned:
        raise ControlError("系统代理尚未恢复，请重试。")
    message = ("已恢复接管前的系统代理设置。" if len(owned) == len(saved["applied"])
               else "已恢复仍由 ai-route 管理的设置，并保留桌面的其他修改。")
    (subscription.directory()/BACKUP).unlink(missing_ok=True)
    return message
