"""Cross-platform OS helpers for Linux and Windows."""
import contextlib
import ctypes
from ctypes import wintypes
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

IS_WINDOWS = sys.platform == "win32"

if not IS_WINDOWS:
    import fcntl
else:
    import msvcrt


def resource_dir():
    """Return the directory holding Ferry's bundled runtime, rules and brand assets."""
    frozen = getattr(sys, "_MEIPASS", None)
    if frozen:
        return Path(frozen)
    return Path(__file__).resolve().parent


def default_state_dir():
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home() / "AppData/Local")
        return Path(base) / "Ferry"
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base) / "ferry"


def default_antigravity_log():
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData/Roaming")
        return Path(base) / "Antigravity/logs/language_server.log"
    return Path.home() / ".config/Antigravity/logs/language_server.log"


def popen_kwargs():
    """Hide console windows for background child processes on Windows."""
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def curl_bin():
    if IS_WINDOWS:
        return shutil.which("curl.exe") or shutil.which("curl") or "curl.exe"
    return shutil.which("curl") or "curl"


def atomic_write_text(path, text, *, encoding="utf-8", mode=None):
    """Write text atomically, closing the temporary file before replacing (Windows-safe)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None and not IS_WINDOWS:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(path, data, *, ensure_ascii=False, allow_nan=False, mode=None):
    payload = json.dumps(data, ensure_ascii=ensure_ascii, allow_nan=allow_nan)
    atomic_write_text(path, payload, encoding="utf-8", mode=mode)


@contextlib.contextmanager
def lock_file(path, *, wait=True):
    """Advisory exclusive file lock supporting both POSIX flock and Win32 msvcrt."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        with path.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield handle
        return
    with path.open("a+b") as handle:
        handle.seek(0)
        if handle.seek(0, os.SEEK_END) == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        mode = msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK
        try:
            msvcrt.locking(handle.fileno(), mode, 1)
        except OSError as err:
            if not wait:
                raise BlockingIOError from err
            raise
        try:
            yield handle
        finally:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass


_VIRTUAL_HINT = ("wintun", "sing-tun", "mihomo", "clash", "flclash", "tailscale",
                 "wireguard", "zerotier", "vethernet", "wsl", "hyper-v", "vmware", "virtualbox")


def parse_win_uplink_json(raw):
    """Pick the best physical default route adapter and DNS list from CIM JSON output."""
    if not raw or not raw.strip():
        return None, []
    try:
        data = json.loads(raw)
    except ValueError:
        return None, []
    entries = data if isinstance(data, list) else [data]
    candidates = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        alias = str(item.get("Alias") or "").strip()
        desc = str(item.get("Description") or "").strip()
        if not alias:
            continue
        lowered = (alias + " " + desc).lower()
        virtual = any(hint in lowered for hint in _VIRTUAL_HINT)
        try:
            metric = int(item.get("Metric", 9999))
        except (TypeError, ValueError):
            metric = 9999
        family = int(item.get("Family", 4))
        raw_dns = item.get("Dns") or []
        if isinstance(raw_dns, str):
            raw_dns = [raw_dns]
        v4, v6 = [], []
        for server in raw_dns:
            try:
                addr = ipaddress.ip_address(str(server).split("%", 1)[0])
            except ValueError:
                continue
            if addr.is_loopback or addr.is_link_local:
                continue
            if addr.version == 4 and addr not in ipaddress.IPv4Network("198.18.0.0/15"):
                v4.append(str(addr))
            elif addr.version == 6:
                v6.append(str(addr))
        candidates.append((virtual, family != 4, metric, alias, v4 or v6))
    if not candidates:
        return None, []
    candidates.sort()
    _, _, _, alias, dns = candidates[0]
    return alias, dns


def win_uplink_and_dns():
    """Query active default route interface alias and DNS servers on Windows."""
    script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$routes = Get-NetRoute -DestinationPrefix '0.0.0.0/0','::/0' -ErrorAction SilentlyContinue "
        "| Where-Object { $_.NextHop -ne '0.0.0.0' -and $_.NextHop -ne '::' }; "
        "$out = foreach ($r in $routes) { "
        "$a = Get-NetAdapter -InterfaceIndex $r.InterfaceIndex -ErrorAction SilentlyContinue; "
        "if ($a -and $a.Status -eq 'Up') { "
        "$dns = (Get-DnsClientServerAddress -InterfaceIndex $r.InterfaceIndex -ErrorAction SilentlyContinue).ServerAddresses; "
        "$fam = if ($r.DestinationPrefix -eq '0.0.0.0/0') { 4 } else { 6 }; "
        "[PSCustomObject]@{ Alias=$a.Name; Description=$a.InterfaceDescription; "
        "Metric=([int]$r.RouteMetric + [int]$r.InterfaceMetric); "
        "Family=$fam; Dns=@($dns) } } }; "
        "$out | ConvertTo-Json -Compress -Depth 3"
    )
    try:
        raw = subprocess.check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            timeout=15, text=True, encoding="utf-8", errors="replace",
            stderr=subprocess.DEVNULL, **popen_kwargs())
    except (OSError, subprocess.SubprocessError):
        return None, []
    return parse_win_uplink_json(raw)


def win_local_apps(port, compat_port=7890):
    """Map local loopback client endpoints (ip, port) -> (app_name, 'process') via iphlpapi."""
    if not IS_WINDOWS:
        return {}
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
        kernel32 = ctypes.WinDLL("kernel32")
    except OSError:
        return {}

    class MIB_TCPROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    AF_INET = 2
    TCP_TABLE_OWNER_PID_CONNECTIONS = 4
    MIB_TCP_STATE_ESTAB = 5
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    size = wintypes.DWORD(0)
    iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_CONNECTIONS, 0)
    if not size.value:
        return {}
    buf = ctypes.create_string_buffer(size.value)
    if iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False, AF_INET, TCP_TABLE_OWNER_PID_CONNECTIONS, 0) != 0:
        return {}

    count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
    rows = (MIB_TCPROW_OWNER_PID * count).from_buffer(buf, ctypes.sizeof(wintypes.DWORD))
    exe_cache = {}

    def process_path(pid):
        if pid in exe_cache:
            return exe_cache[pid]
        name = ""
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                buf_len = wintypes.DWORD(1024)
                path_buf = ctypes.create_unicode_buffer(buf_len.value)
                if kernel32.QueryFullProcessImageNameW(handle, 0, path_buf, ctypes.byref(buf_len)):
                    name = path_buf.value
            finally:
                kernel32.CloseHandle(handle)
        exe_cache[pid] = name
        return name

    apps = {}
    targets = {port, compat_port}
    for row in rows:
        if row.dwState != MIB_TCP_STATE_ESTAB:
            continue
        remote_ip = socket.inet_ntoa(row.dwRemoteAddr.to_bytes(4, "little"))
        remote_port = socket.ntohs(row.dwRemotePort & 0xFFFF)
        if remote_ip != "127.0.0.1" or remote_port not in targets:
            continue
        local_ip = socket.inet_ntoa(row.dwLocalAddr.to_bytes(4, "little"))
        local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
        path = process_path(row.dwOwningPid)
        base = os.path.basename(path)
        if base.lower().endswith(".exe"):
            base = base[:-4]
        if base:
            apps[(local_ip, local_port)] = (base[:80], "process")
    return apps


_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_NAME = "Ferry"


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    script = Path(__file__).resolve().with_name("ferry_win.py")
    return f'"{sys.executable}" "{script}"'


def autostart_enabled():
    if not IS_WINDOWS:
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_READ) as key:
            value, _ = winreg.QueryValueEx(key, _RUN_NAME)
            return bool(value)
    except OSError:
        return False


def set_autostart(enabled):
    if not IS_WINDOWS:
        return False
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, _RUN_NAME, 0, winreg.REG_SZ, autostart_command())
        else:
            try:
                winreg.DeleteValue(key, _RUN_NAME)
            except FileNotFoundError:
                pass
    return enabled
