"""Windows system proxy management via Internet Settings registry and WinINet."""
from contextlib import contextmanager
import ctypes
import json

import control
import platform_ops
import subscription

BACKUP = "desktop-proxy.json"
REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
ENV_PATH = r"Environment"
ENV_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
DEFAULT_BYPASS = (
    "localhost;127.*;10.*;172.16.*;172.17.*;172.18.*;172.19.*;172.20.*;172.21.*;"
    "172.22.*;172.23.*;172.24.*;172.25.*;172.26.*;172.27.*;172.28.*;172.29.*;"
    "172.30.*;172.31.*;192.168.*;<local>"
)


class RegistryBackend:
    """Live Windows HKCU Internet Settings and User Environment backend."""

    def read(self):
        import winreg
        values = {}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_READ) as key:
                for name in ("ProxyEnable", "ProxyServer", "ProxyOverride"):
                    try:
                        values[name], _ = winreg.QueryValueEx(key, name)
                    except FileNotFoundError:
                        values[name] = None
        except OSError as err:
            raise control.ControlError("无法读取 Windows 系统代理设置。") from err
        return values

    def write(self, updates):
        import winreg
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_PATH) as key:
                for name, value in updates.items():
                    if value is None:
                        try:
                            winreg.DeleteValue(key, name)
                        except FileNotFoundError:
                            pass
                    elif isinstance(value, int):
                        winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, value)
                    else:
                        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))
        except OSError as err:
            raise control.ControlError("无法写入 Windows 系统代理设置。") from err
        self.notify()

    def read_env(self):
        import winreg
        values = {}
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ENV_PATH, 0, winreg.KEY_READ) as key:
                for name in (*ENV_PROXY_KEYS, "NO_PROXY"):
                    try:
                        values[name], _ = winreg.QueryValueEx(key, name)
                    except FileNotFoundError:
                        values[name] = None
        except OSError:
            return {name: None for name in (*ENV_PROXY_KEYS, "NO_PROXY")}
        return values

    def write_env(self, updates):
        import winreg
        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, ENV_PATH) as key:
                for name, value in updates.items():
                    if value is None:
                        try:
                            winreg.DeleteValue(key, name)
                        except FileNotFoundError:
                            pass
                    else:
                        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))
        except OSError:
            return
        self.notify_env()

    def notify(self):
        try:
            wininet = ctypes.WinDLL("wininet")
            INTERNET_OPTION_SETTINGS_CHANGED = 39
            INTERNET_OPTION_REFRESH = 37
            wininet.InternetSetOptionW(None, INTERNET_OPTION_SETTINGS_CHANGED, None, 0)
            wininet.InternetSetOptionW(None, INTERNET_OPTION_REFRESH, None, 0)
        except OSError:
            pass

    def notify_env(self):
        try:
            user32 = ctypes.WinDLL("user32")
            HWND_BROADCAST = 0xFFFF
            WM_SETTINGCHANGE = 0x001A
            SMTO_ABORTIFHUNG = 0x0002
            result = ctypes.c_size_t()
            user32.SendMessageTimeoutW(
                HWND_BROADCAST, WM_SETTINGCHANGE, 0,
                ctypes.c_wchar_p("Environment"), SMTO_ABORTIFHUNG, 1000, ctypes.byref(result),
            )
        except OSError:
            pass


_BACKEND = RegistryBackend()


def backend():
    return _BACKEND


@contextmanager
def desktop_lock():
    with platform_ops.lock_file(subscription.private_dir(subscription.directory()) / "desktop.lock"):
        yield


def target(port=None):
    port = port or subscription.proxy_port()
    return {
        "ProxyEnable": 1,
        "ProxyServer": f"127.0.0.1:{port}",
        "ProxyOverride": DEFAULT_BYPASS,
    }


def target_env(port=None):
    port = port or subscription.proxy_port()
    address = f"http://127.0.0.1:{port}"
    return {
        "HTTP_PROXY": address,
        "HTTPS_PROXY": address,
        "ALL_PROXY": address,
        "NO_PROXY": DEFAULT_NO_PROXY,
    }


def backup():
    try:
        saved = json.loads((subscription.directory() / BACKUP).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(saved, dict) or not isinstance(saved.get("applied"), dict):
        raise control.ControlError("系统代理状态记录无法读取。")
    return saved


def status():
    saved = backup()
    if not saved:
        return "off"
    current = backend().read()
    applied = saved["applied"]
    matched = (current.get("ProxyEnable") == applied.get("ProxyEnable")
               and current.get("ProxyServer") == applied.get("ProxyServer"))
    return "on" if matched else "external"


def _apply_env(reg, env_desired):
    if hasattr(reg, "write_env"):
        reg.write_env(env_desired)


def _clear_env(reg, saved):
    if not (hasattr(reg, "read_env") and hasattr(reg, "write_env")):
        return
    env_applied = (saved or {}).get("env_applied") or target_env()
    current_env = reg.read_env()
    updates = {}
    for key, val in env_applied.items():
        if current_env.get(key) == val:
            updates[key] = None
    if updates:
        reg.write_env(updates)


def claim(*, refresh_environment=True):
    with desktop_lock():
        if subscription.stopped() or not subscription.enabled():
            return ""
        reg = backend()
        desired = target()
        env_desired = target_env()
        saved = backup()
        owned = (saved is not None and saved["applied"] == desired
                 and saved.get("env_applied") == env_desired)
        current = reg.read()
        if owned and current.get("ProxyEnable") == 1 and current.get("ProxyServer") == desired["ProxyServer"]:
            if refresh_environment:
                _apply_env(reg, env_desired)
            return "系统代理已由 Ferry 接管。"
        subscription.wait_ready()
        if not owned:
            subscription.write_private(BACKUP, {"applied": desired, "env_applied": env_desired})
        reg.write(desired)
        _apply_env(reg, env_desired)
    return "系统代理已由 Ferry 接管。"


def direct(*, force=False):
    with desktop_lock():
        saved = backup()
        if not saved and not force:
            return ""
        reg = backend()
        current = reg.read()
        applied = saved["applied"] if saved else target()
        # Only disable Windows system proxy if it still points to Ferry (don't clobber Clash/other proxy).
        if (current.get("ProxyEnable") == 1
                and current.get("ProxyServer") in (applied.get("ProxyServer"), f"127.0.0.1:{subscription.proxy_port()}", "")):
            reg.write({"ProxyEnable": 0})
        _clear_env(reg, saved)
        (subscription.directory() / BACKUP).unlink(missing_ok=True)
    return "系统代理已关闭，使用原始网络。"
