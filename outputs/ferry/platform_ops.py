"""Cross-platform OS helpers for Linux and Windows."""
import contextlib
import ctypes
from ctypes import wintypes
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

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


def default_antigravity_cli_log_dir():
    return Path.home() / ".gemini/antigravity/log"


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
        if wait:
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        else:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as err:
                raise BlockingIOError from err
        try:
            yield handle
        finally:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass


_VIRTUAL_HINT = ("wintun", "sing-tun", "sing-box", "mihomo", "clash", "flclash", "meta",
                 "tunnel", "utun", "tap-", "tailscale", "wireguard", "zerotier",
                 "vethernet", "wsl", "hyper-v", "vmware", "virtualbox", "nekobox",
                 "openvpn", "openconnect", "loopback")
_FAKE_IP_V4 = ipaddress.IPv4Network("198.18.0.0/15")
_FAKE_IP_V6 = (ipaddress.IPv6Network("fc00::/7"), ipaddress.IPv6Network("2001:2::/48"))


def _is_virtual_ip(raw_ip):
    try:
        addr = ipaddress.ip_address(str(raw_ip).split("%", 1)[0])
    except ValueError:
        return False
    if addr.version == 4:
        return addr in _FAKE_IP_V4
    return any(addr in net for net in _FAKE_IP_V6)


_WIN_UPLINK_CACHE = {"alias": None, "ifindex": None, "dns": [], "ts": 0.0}


def _parse_win_uplink_details(raw):
    """Pick the best physical default route adapter, DNS list, and InterfaceIndex from CIM JSON."""
    if not raw or not raw.strip():
        return None, [], None
    try:
        data = json.loads(raw)
    except ValueError:
        return None, [], None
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
        nexthop = str(item.get("NextHop") or "").strip()
        virtual = any(hint in lowered for hint in _VIRTUAL_HINT) or _is_virtual_ip(nexthop)
        try:
            metric = int(item.get("Metric", 9999))
        except (TypeError, ValueError):
            metric = 9999
        try:
            ifindex = int(item.get("IfIndex")) if item.get("IfIndex") is not None else None
        except (TypeError, ValueError):
            ifindex = None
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
            if addr.version == 4 and addr not in _FAKE_IP_V4:
                v4.append(str(addr))
            elif addr.version == 6 and not any(addr in net for net in _FAKE_IP_V6):
                v6.append(str(addr))
        if raw_dns and not (v4 or v6) and any(_is_virtual_ip(s) for s in raw_dns):
            virtual = True
        candidates.append((virtual, family != 4, metric, alias, v4 or v6, ifindex))
    if not candidates:
        return None, [], None
    candidates.sort()
    _, _, _, alias, dns, ifindex = candidates[0]
    return alias, dns, ifindex


def parse_win_uplink_json(raw):
    """Pick the best physical default route adapter and DNS list from CIM JSON output."""
    alias, dns, _ = _parse_win_uplink_details(raw)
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
        "[PSCustomObject]@{ Alias=$a.Name; Description=$a.InterfaceDescription; NextHop=$r.NextHop; "
        "IfIndex=[int]$r.InterfaceIndex; Metric=([int]$r.RouteMetric + [int]$r.InterfaceMetric); "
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
    alias, dns, ifindex = _parse_win_uplink_details(raw)
    if alias:
        _WIN_UPLINK_CACHE.update(alias=alias, ifindex=ifindex, dns=list(dns), ts=time.monotonic())
    return alias, dns


def _win_uplink_ifindex():
    now = time.monotonic()
    if _WIN_UPLINK_CACHE["ifindex"] and now - _WIN_UPLINK_CACHE["ts"] < 60:
        return _WIN_UPLINK_CACHE["ifindex"]
    win_uplink_and_dns()
    return _WIN_UPLINK_CACHE["ifindex"]


def _dns_query_udp(host, server, qtype, timeout=2.5, ifindex=None):
    tid = secrets.randbelow(65536)
    labels = host.rstrip(".").encode("idna").split(b".")
    if not labels or any(not part or len(part) > 63 for part in labels):
        return []
    qname = b"".join(bytes([len(part)]) + part for part in labels) + b"\x00"
    packet = struct.pack("!HHHHHH", tid, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", qtype, 1)
    af = socket.AF_INET6 if ":" in server else socket.AF_INET
    with socket.socket(af, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        if IS_WINDOWS and ifindex:
            try:
                if af == socket.AF_INET:
                    # Windows IP_UNICAST_IF (31) expects interface index in network byte order.
                    sock.setsockopt(socket.IPPROTO_IP, 31, struct.pack("!I", int(ifindex)))
                else:
                    # Windows IPV6_UNICAST_IF (31) expects interface index in host byte order.
                    sock.setsockopt(socket.IPPROTO_IPV6, 31, struct.pack("I", int(ifindex)))
            except OSError:
                pass
        sock.sendto(packet, (server, 53))
        data, _ = sock.recvfrom(4096)
    if len(data) < 12:
        return []
    resp_id, _, qd, an, _, _ = struct.unpack("!HHHHHH", data[:12])
    if resp_id != tid:
        return []

    def skip_name(buf, pos):
        steps = 0
        while pos < len(buf) and steps < 128:
            length = buf[pos]
            if length == 0:
                return pos + 1
            if (length & 0xC0) == 0xC0:
                return pos + 2
            pos += 1 + length
            steps += 1
        return len(buf)

    off = 12
    for _ in range(qd):
        off = skip_name(data, off) + 4
    ips = []
    for _ in range(an):
        if off >= len(data):
            break
        off = skip_name(data, off)
        if off + 10 > len(data):
            break
        rtype, _, _, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        rdata = data[off:off + rdlen]
        off += rdlen
        if rtype == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(rdata))
        elif rtype == 28 and rdlen == 16:
            ips.append(socket.inet_ntop(socket.AF_INET6, rdata))
    return ips


def _usable_relay_ip(text):
    try:
        addr = ipaddress.ip_address(str(text).split("%", 1)[0])
    except ValueError:
        return None
    if addr.is_unspecified or addr.is_loopback or addr.is_multicast or addr.is_link_local:
        return None
    if _is_virtual_ip(addr):
        return None
    return str(addr)


def win_resolve_host(host, dns_servers=None, timeout=2.5):
    """Resolve host via physical uplink DNS bound with IP_UNICAST_IF to bypass Fake-IP TUN adapters."""
    direct = _usable_relay_ip(host)
    if direct:
        return direct
    ifindex = _win_uplink_ifindex() if IS_WINDOWS else None
    servers = list(dns_servers or ())
    if not servers:
        if _WIN_UPLINK_CACHE["dns"]:
            servers = list(_WIN_UPLINK_CACHE["dns"])
        else:
            _, servers = win_uplink_and_dns()
            ifindex = _WIN_UPLINK_CACHE["ifindex"]
    if ifindex:
        for fallback in ("223.5.5.5", "119.29.29.29"):
            if fallback not in servers:
                servers.append(fallback)
    for server in servers:
        for qtype in (1, 28):
            try:
                for candidate in _dns_query_udp(host, server, qtype, timeout=timeout, ifindex=ifindex):
                    usable = _usable_relay_ip(candidate)
                    if usable:
                        return usable
            except OSError:
                continue
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        infos.sort(key=lambda item: item[0] != socket.AF_INET)
        for info in infos:
            usable = _usable_relay_ip(info[4][0])
            if usable:
                return usable
    except OSError:
        pass
    raise socket.gaierror(f"unable to resolve physical IP for {host}")


def win_app_name(path):
    win_path = PureWindowsPath(path or "")
    base = win_path.name
    if base.lower().endswith(".exe"):
        base = base[:-4]
    if not base:
        return ""
    if any(p.casefold() in ("antigravity", "antigravity ide") or p.casefold().startswith("antigravity-")
           for p in win_path.parts):
        return "Antigravity"
    return {
        "codex": "Codex",
        "chrome": "Chrome",
        "msedge": "Edge",
        "firefox": "Firefox",
        "chatgpt": "ChatGPT",
        "antigravity": "Antigravity",
        "agy": "Antigravity",
    }.get(base.lower(), base[:80])


def win_local_apps(port, compat_port=7890):
    """Map local IPv4/IPv6 loopback client endpoints (ip, port) -> (app_name, 'process') via iphlpapi."""
    if not IS_WINDOWS:
        return {}
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
        kernel32 = ctypes.WinDLL("kernel32")
        # These APIs take pointer-sized handles, including on 64-bit Windows.
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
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

    class MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("ucLocalAddr", ctypes.c_ubyte * 16),
            ("dwLocalScopeId", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("ucRemoteAddr", ctypes.c_ubyte * 16),
            ("dwRemoteScopeId", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwState", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    AF_INET = 2
    AF_INET6 = 23
    TCP_TABLE_OWNER_PID_CONNECTIONS = 4
    MIB_TCP_STATE_ESTAB = 5
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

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

    def read_table(family, row_type):
        size = wintypes.DWORD(0)
        for _ in range(3):
            rc = iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_CONNECTIONS, 0)
            if not size.value:
                return ()
            # Add modest headroom in case new sockets open between sizing and capture.
            buf_size = wintypes.DWORD(size.value + ctypes.sizeof(row_type) * 16)
            buf = ctypes.create_string_buffer(buf_size.value)
            rc = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(buf_size), False, family, TCP_TABLE_OWNER_PID_CONNECTIONS, 0)
            if rc == 0:
                count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD)).contents.value
                return (row_type * count).from_buffer(buf, ctypes.sizeof(wintypes.DWORD))
            if rc != 122:  # ERROR_INSUFFICIENT_BUFFER
                return ()
            size = buf_size
        return ()

    apps = {}
    targets = {port, compat_port}

    for row in read_table(AF_INET, MIB_TCPROW_OWNER_PID):
        if row.dwState != MIB_TCP_STATE_ESTAB:
            continue
        remote_ip = socket.inet_ntoa(row.dwRemoteAddr.to_bytes(4, "little"))
        remote_port = socket.ntohs(row.dwRemotePort & 0xFFFF)
        if remote_ip != "127.0.0.1" or remote_port not in targets:
            continue
        local_ip = socket.inet_ntoa(row.dwLocalAddr.to_bytes(4, "little"))
        local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
        name = win_app_name(process_path(row.dwOwningPid))
        if name:
            apps[(local_ip, local_port)] = (name, "process")

    for row in read_table(AF_INET6, MIB_TCP6ROW_OWNER_PID):
        if row.dwState != MIB_TCP_STATE_ESTAB:
            continue
        remote_port = socket.ntohs(row.dwRemotePort & 0xFFFF)
        if remote_port not in targets:
            continue
        remote_v6 = ipaddress.IPv6Address(bytes(row.ucRemoteAddr))
        remote_norm = remote_v6.ipv4_mapped or remote_v6
        if not remote_norm.is_loopback:
            continue
        local_v6 = ipaddress.IPv6Address(bytes(row.ucLocalAddr))
        local_ip = str(local_v6.ipv4_mapped or local_v6)
        local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
        name = win_app_name(process_path(row.dwOwningPid))
        if name:
            apps[(local_ip, local_port)] = (name, "process")

    return apps


_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_NAME = "Ferry"


def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --minimized'
    script = Path(__file__).resolve().with_name("ferry_win.py")
    return f'"{sys.executable}" "{script}" --minimized'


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


_WIN_JOB_HANDLE = None


def create_win_kill_job():
    """Create a Win32 Job Object configured with KILL_ON_JOB_CLOSE."""
    if not IS_WINDOWS:
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        # KILL_ON_JOB_CLOSE (0x2000) | BREAKAWAY_OK (0x0800) so the updater installer can detach cleanly.
        info.BasicLimitInformation.LimitFlags = 0x00002000 | 0x00000800
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k32.CloseHandle(job)
            return None
        return job
    except OSError:
        return None


def assign_win_job(job_handle, process_handle=None):
    """Assign a process (defaults to current process) to a Win32 Job Object."""
    if not IS_WINDOWS or not job_handle:
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.argtypes = []
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        target = process_handle if process_handle is not None else k32.GetCurrentProcess()
        return bool(k32.AssignProcessToJobObject(job_handle, target))
    except OSError:
        return False


def close_win_handle(handle):
    if not IS_WINDOWS or not handle:
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        return bool(k32.CloseHandle(handle))
    except OSError:
        return False


def enable_win_kill_on_close():
    """Bind current process tree to a KILL_ON_JOB_CLOSE Job Object so child cores never orphan."""
    global _WIN_JOB_HANDLE
    if not IS_WINDOWS:
        return False
    if _WIN_JOB_HANDLE is not None:
        return True
    job = create_win_kill_job()
    if not job:
        return False
    if not assign_win_job(job):
        close_win_handle(job)
        return False
    _WIN_JOB_HANDLE = job
    return True
