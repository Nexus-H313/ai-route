"""Keep AI desktop clients sharing Ferry's owned system proxy without TUN."""
import ast
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse


GENERATED = "# Desktop entry managed by ferry for managed desktop launchers\n"
LEGACY_GENERATED = (
    "# Desktop entry managed by ferry for the system Antigravity launcher\n",
    "# Desktop entry managed by ai-route for the system Antigravity launcher\n",
)
ALL_GENERATED = (GENERATED, *LEGACY_GENERATED)

DEFAULT_BYPASS = ("localhost", "127.0.0.1", "::1", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
_FIELD_CODES = frozenset({"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"})
_PROXY_PORT_ASSIGN_RE = re.compile(
    r"""^\s*(?:export\s+)?(?:http|https|all)_proxy\s*=\s*['"]?(?:https?|socks5h?)://(?:127\.0\.0\.1|localhost):(\d+)""",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class ManagedApp:
    id: str
    label: str
    names: frozenset
    fallback_cmd: tuple


def _stem_matches(app_id, stem):
    low = stem.lower()
    if app_id == "antigravity":
        return "antigravity" in low
    if app_id == "codex":
        return "chatgpt" in low or "codex" in low
    if app_id == "claude":
        return low in ("claude", "claude-desktop", "com.anthropic.claude") or "claude-desktop" in low
    if app_id == "vscode":
        return (
            low in ("code", "code-insiders", "code-oss", "vscodium")
            or "vscode" in low
            or "visual-studio-code" in low
        )
    if app_id == "cursor":
        return low == "cursor" or low.endswith(".cursor") or low.startswith("cursor-")
    return False


MANAGED_APPS = (
    ManagedApp(
        id="antigravity",
        label="Antigravity",
        names=frozenset({
            "antigravity",
            "google antigravity",
            "antigravity app",
            "google antigravity app",
        }),
        fallback_cmd=("antigravity",),
    ),
    ManagedApp(
        id="codex",
        label="Codex / ChatGPT",
        names=frozenset({
            "chatgpt",
            "codex",
            "openai codex",
            "chatgpt desktop",
        }),
        fallback_cmd=("chatgpt",),
    ),
    ManagedApp(
        id="claude",
        label="Claude",
        names=frozenset({
            "claude",
            "claude desktop",
        }),
        fallback_cmd=("claude-desktop",),
    ),
    ManagedApp(
        id="vscode",
        label="VS Code",
        names=frozenset({
            "visual studio code",
            "visual studio code - insiders",
            "visual studio code - url handler",
            "code - oss",
            "vscodium",
        }),
        fallback_cmd=("code",),
    ),
    ManagedApp(
        id="cursor",
        label="Cursor",
        names=frozenset({
            "cursor",
            "cursor - url handler",
        }),
        fallback_cmd=("cursor",),
    ),
)

APPS_BY_ID = {app.id: app for app in MANAGED_APPS}


def match_app_stem(stem):
    for app in MANAGED_APPS:
        if _stem_matches(app.id, stem):
            return app
    return None


def match_app_entry(stem, display_name):
    app = match_app_stem(stem)
    if app is not None and display_name.casefold() in app.names:
        return app
    return None


def exec_prefix():
    path = str(Path(__file__).resolve())
    # Escape the quoted Exec argument, then the surrounding desktop key-file value.
    arg = "".join("\\" + ch if ch in '"`$\\' else ch for ch in path)
    return '/usr/bin/python3 "' + arg.replace("\\", "\\\\").replace("%", "%%") + '" launch '


def _strip_prefix(command, prefix):
    if command.startswith(prefix):
        return command[len(prefix):]
    # Also strip a legacy wrapper path when upgrading from ~/.local/share/gemini-route.
    marker = '/desktop_client.py" launch '
    if command.startswith('/usr/bin/python3 "') and marker in command:
        _, _, rest = command.partition(marker)
        return rest
    return command


def rewrite(text, active):
    prefix = exec_prefix()
    result = []
    for line in text.splitlines(keepends=True):
        if line.startswith("Exec="):
            command = _strip_prefix(line[len("Exec="):], prefix)
            line = "Exec=" + (prefix if active else "") + command
        result.append(line)
    return "".join(result)


def store_entry(path, text, mode):
    fd, tmp_name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
        os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _desktop_dirs():
    from gi.repository import GLib
    user = Path(GLib.get_user_data_dir()) / "applications"
    dirs = [Path(root) / "applications" for root in GLib.get_system_data_dirs()]
    return user, dirs


def sync_entries(user_dir, system_dirs, active):
    from gi.repository import GLib
    entries = {}
    for directory in [user_dir, *system_dirs]:
        if directory.is_dir():
            for file in directory.glob("*.desktop"):
                if match_app_stem(file.stem) is not None:
                    entries.setdefault(file.name, []).append(file)
    managed = []
    for name, paths in sorted(entries.items()):
        local = user_dir / name
        if local.is_symlink():
            continue
        try:
            original = local.read_text(encoding="utf-8") if local.is_file() else ""
            overlay = original.startswith(ALL_GENERATED)
            source = next((p for p in paths if p != local), None) if overlay or not original else local
            if source is None or (source != local and not active):
                if overlay:
                    local.unlink()
                continue
            raw = source.read_text(encoding="utf-8")
            keys = GLib.KeyFile()
            keys.load_from_data(raw, len(raw.encode()), GLib.KeyFileFlags.NONE)
            display_name = keys.get_string("Desktop Entry", "Name")
            app = match_app_entry(Path(name).stem, display_name)
            if app is None:
                if overlay:
                    local.unlink()
                continue
            content = rewrite(raw, active)
            if source != local:
                content = GENERATED + content
            if content != original:
                user_dir.mkdir(parents=True, exist_ok=True)
                store_entry(local, content, stat.S_IMODE(source.stat().st_mode) & 0o777)
            if active:
                managed.append(app.id)
        except (ValueError, OSError, GLib.Error) as err:
            print(f"桌面客户端入口未同步：{name} ({type(err).__name__})", file=sys.stderr)
    return list(dict.fromkeys(managed))


def sync_launcher(active):
    user, dirs = _desktop_dirs()
    return sync_entries(user, dirs, bool(active))


def sync():
    import subscription
    import system_proxy
    return sync_launcher((subscription.directory() / system_proxy.BACKUP).exists())


def _parse_gvariant_literal(raw):
    text = raw.strip()
    if text.startswith("@as "):
        text = text[4:].strip()
    if text == "true":
        return True
    if text == "false":
        return False
    return ast.literal_eval(text)


def _gsettings_get(path):
    """Read a GNOME proxy key via gsettings CLI so launch() spawns zero GLib/dconf threads before execvp."""
    gsettings = shutil.which("gsettings")
    if not gsettings:
        return None
    child, _, key = path.rpartition("/")
    schema = f"org.gnome.system.proxy.{child}" if child else "org.gnome.system.proxy"
    try:
        res = subprocess.run(
            [gsettings, "get", schema, key],
            check=True, capture_output=True, text=True, timeout=3,
        )
        return _parse_gvariant_literal(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, SyntaxError):
        return None


def _proxy_status_safe(system_proxy_module):
    """Check Ferry proxy ownership without creating Gio.Settings threads in the execvp process."""
    if not inspect.isfunction(system_proxy_module.status) or not isinstance(system_proxy_module.Desktop, type):
        return system_proxy_module.status()
    saved = system_proxy_module.backup()
    if not saved:
        return "off"
    if saved.get("backend") == "kde":
        return "on" if system_proxy_module.KdeDesktop().read(saved["applied"]) == saved["applied"] else "external"
    if shutil.which("gsettings"):
        applied = saved["applied"]
        for path, expected in applied.items():
            actual = _gsettings_get(path)
            if actual is None:
                return system_proxy_module.status()
            if actual != expected:
                return "external"
        return "on"
    return system_proxy_module.status()


def _bypass_hosts(system_proxy_module):
    saved = None
    try:
        saved = system_proxy_module.backup()
    except Exception:
        saved = None
    if isinstance(saved, dict) and saved.get("backend") == "kde":
        try:
            raw = system_proxy_module.KdeDesktop().read(["NoProxyFor"]).get("NoProxyFor", "")
        except Exception:
            raw = system_proxy_module.KDE_BYPASS
        hosts = [part.strip() for part in raw.split(",") if part.strip()]
        return hosts or list(DEFAULT_BYPASS)
    if isinstance(system_proxy_module.Desktop, type) and shutil.which("gsettings"):
        ignored = _gsettings_get("ignore-hosts")
        if isinstance(ignored, list):
            return [str(item) for item in ignored if item]
    try:
        return list(system_proxy_module.Desktop().read(["ignore-hosts"])["ignore-hosts"])
    except Exception:
        return list(DEFAULT_BYPASS)


def proxy_environment(port=None, base_env=None, *, require_active=True):
    """Return a copy of base_env populated with Ferry's active proxy variables."""
    import subscription
    import system_proxy
    env = dict(os.environ if base_env is None else base_env)
    if require_active and _proxy_status_safe(system_proxy) != "on":
        return env
    proxy_port = subscription.proxy_port() if port is None else int(port)
    address = f"http://127.0.0.1:{proxy_port}"
    ignored = _bypass_hosts(system_proxy)
    bypass = ["localhost", "127.0.0.1", "::1", *ignored]
    for key in ("no_proxy", "NO_PROXY"):
        bypass.extend(filter(None, env.get(key, "").split(",")))
    for key in ("http_proxy", "https_proxy", "all_proxy"):
        env[key] = env[key.upper()] = address
    env["no_proxy"] = env["NO_PROXY"] = ",".join(dict.fromkeys(bypass))
    return env


def launch(argv):
    try:
        updated = proxy_environment(base_env=os.environ, require_active=True)
        os.environ.update(updated)
    except Exception as err:
        print(f"无法读取系统代理设置 ({type(err).__name__})", file=sys.stderr)
    os.execvp(argv[0], argv)


def _parse_environ_bytes(raw):
    env = {}
    for entry in raw.split(b"\0"):
        if b"=" in entry:
            key, _, val = entry.partition(b"=")
            try:
                env[key.decode("utf-8", errors="replace")] = val.decode("utf-8", errors="replace")
            except Exception:
                continue
    return env


def _classify_process(cmdline, env):
    """Classify a running Linux process as (app_id, role) or None."""
    if not cmdline:
        return None
    exe = cmdline[0]
    base = Path(exe).name.lower()
    joined = " ".join(cmdline).lower()
    is_chromium_helper = any(arg.startswith("--type=") for arg in cmdline[1:]) or "crashpad" in base

    # Native agent / language-server backends are the most authoritative signal.
    originator = env.get("CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "").strip().lower()
    if base == "codex" or "/codex" in exe.lower():
        if originator == "codex desktop" or "/chatgpt/resources/codex" in exe.lower():
            return ("codex", "backend")
        if originator == "codex_vscode" or "/.vscode/extensions/" in exe.lower():
            return ("vscode", "backend")
        if originator == "codex_cursor" or "/.cursor/extensions/" in exe.lower():
            return ("cursor", "backend")
    if (base.startswith("language_server") or base == "agy") and "antigravity" in joined:
        return ("antigravity", "backend")

    if is_chromium_helper:
        return None

    # Main desktop app processes.
    if base == "chatgpt" and "/chatgpt/" in exe.lower():
        return ("codex", "main")
    if base == "antigravity" and "/antigravity" in exe.lower():
        return ("antigravity", "main")
    if base in ("claude-desktop", "claude") and "--handle-uri" not in cmdline:
        if base == "claude-desktop" or "/claude" in exe.lower():
            return ("claude", "main")
    if base in ("code", "code-insiders", "codium") and (
        "/code/" in exe.lower() or "/vscodium/" in exe.lower() or "/code-insiders/" in exe.lower()
    ):
        return ("vscode", "main")
    if base == "cursor" and "/cursor" in exe.lower():
        return ("cursor", "main")
    return None


def _proxy_matches_port(value, expected_port):
    if not value:
        return False
    parsed = urlparse(value.strip())
    if parsed.scheme.lower() not in ("http", "https", "socks5", "socks5h", "socks"):
        return False
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost") and parsed.port == int(expected_port)


def _effective_proxy(env):
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = (env.get(key) or "").strip()
        if val:
            return val
    return ""


def _inspect_wrapper_conflict(app_id, expected_port, user_dir=None, system_dirs=None):
    """Detect if the active .desktop Exec points to a local shell script hardcoding another proxy port."""
    cmd = resolve_launch_command(app_id, user_dir=user_dir, system_dirs=system_dirs)
    if not cmd:
        return ""
    target = Path(cmd[0])
    if not target.is_absolute() or not target.is_file():
        return ""
    try:
        if target.stat().st_size > 32768:
            return ""
        raw = target.read_bytes()
        if b"\0" in raw[:512]:
            return ""
        text = raw.decode("utf-8", errors="ignore")
    except OSError:
        return ""
    ports = sorted({int(m.group(1)) for m in _PROXY_PORT_ASSIGN_RE.finditer(text) if int(m.group(1)) != int(expected_port)})
    if not ports:
        return ""
    joined = "、".join(str(p) for p in ports)
    return f"启动脚本 {target} 硬编码了旧代理端口 {joined}，会覆盖 Ferry 注入的 {expected_port}"


def network_takeover(port):
    """A fresh heartbeat from the optional root-owned Linux network helper."""
    path = Path(f"/run/ferry-network/{os.getuid()}.json")
    try:
        info = path.stat()
        if info.st_uid != 0 or info.st_mode & 0o022 or time.time() - info.st_mtime > 12:
            return {}
        status = json.loads(path.read_bytes())
        if status.get("port") == port and isinstance(status.get("processes"), dict):
            return status
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}


def _network_helper_stale():
    """Return True if the root-installed takeover helper differs from the packaged /usr/lib/ferry/network copy."""
    src_dir = Path("/usr/lib/ferry/network")
    if not src_dir.is_dir():
        return False
    pairs = (
        (src_dir / "handoff.py", Path("/usr/local/lib/ferry-network/handoff.py")),
        (src_dir / "mark.bpf.o", Path("/usr/local/lib/ferry-network/mark.bpf.o")),
        (src_dir / "ferry-ai-network@.service", Path("/etc/systemd/system/ferry-ai-network@.service")),
    )
    for src, dst in pairs:
        if not src.is_file():
            continue
        try:
            if not dst.is_file() or src.read_bytes() != dst.read_bytes():
                return True
        except OSError:
            return True
    return False


def ensure_network_takeover():
    """Enable the optional system service or verify it without disturbing active connections."""
    import subscription

    subscription.require_running()
    subscription.wait_ready()
    port = subscription.proxy_port()
    unit = f"ferry-ai-network@{os.getuid()}.service"
    deadline = time.monotonic()
    coverage = network_takeover(port)
    if not coverage:
        try:
            active = subprocess.run(["systemctl", "is-active", "--quiet", unit], timeout=5).returncode == 0
            if not active:
                script = Path("/usr/lib/ferry/network/install.sh")
                unit_file = Path("/etc/systemd/system/ferry-ai-network@.service")
                if script.is_file() and (not unit_file.is_file() or _network_helper_stale()):
                    args = ["/bin/sh", str(script), str(os.getuid())]
                elif unit_file.is_file():
                    args = ["/usr/bin/systemctl", "enable", "--now", unit]
                else:
                    raise RuntimeError("此安装缺少系统接管组件，请安装带该组件的 Ferry .deb 包。")
                attempt = subprocess.run(["/usr/bin/pkexec", *args], timeout=120, capture_output=True)
                if attempt.returncode in (126, 127):
                    raise RuntimeError("管理员授权未完成。")
                if attempt.returncode:
                    raise RuntimeError("接管服务启动失败，请检查系统服务 " + unit)
            deadline = time.monotonic() + 10
        except subprocess.TimeoutExpired:
            raise RuntimeError("等待系统服务或管理员授权超时。") from None
        except OSError:
            raise RuntimeError("无法调用系统服务或管理员认证工具。") from None
    while not coverage and time.monotonic() < deadline:
        time.sleep(.25)
        coverage = network_takeover(port)
    if not coverage:
        raise RuntimeError(f"尚未收到端口 {port} 的接管心跳，请检查 {unit}。")
    count = len(coverage["processes"])
    return f"已确认系统接管，端口 {port}，当前登记 {count} 个进程。新连接会自动接入。"


def _covered_by_network(record, processes):
    known_port = processes.get(str(record["pid"]))
    if known_port is None:
        return False
    if not record["proxy"]:
        return True
    try:
        addr = urlparse(record["proxy"])
        return bool(known_port and addr.hostname in ("localhost","127.0.0.1","::1") and addr.port == known_port)
    except ValueError:
        return False


def audit_running_clients(expected_port=None, proc_root=Path("/proc"), *, uid=None, user_dir=None, system_dirs=None):
    """Inspect running AI desktop clients and report those missing or mismatching Ferry's proxy."""
    if expected_port is None:
        import subscription
        expected_port = subscription.proxy_port()
    expected_port = int(expected_port)
    current_uid = os.getuid() if uid is None else uid
    grouped = {}
    covered = network_takeover(expected_port).get("processes", {}) if proc_root == Path("/proc") else {}

    if not proc_root.is_dir():
        return []

    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if entry.stat().st_uid != current_uid:
                continue
            raw_cmd = (entry / "cmdline").read_bytes()
            if not raw_cmd:
                continue
            cmdline = [part.decode("utf-8", errors="replace") for part in raw_cmd.split(b"\0") if part]
            raw_env = (entry / "environ").read_bytes()
        except OSError:
            continue
        env = _parse_environ_bytes(raw_env)
        classified = _classify_process(cmdline, env)
        if classified is None:
            continue
        app_id, role = classified
        rec = grouped.setdefault(app_id, {"main": [], "backend": []})
        rec[role].append({
            "pid": pid,
            "cmdline": cmdline,
            "proxy": _effective_proxy(env),
        })

    issues = []
    for app in MANAGED_APPS:
        rec = grouped.get(app.id)
        if not rec:
            continue
        # Prefer checking native backend processes when present; fall back to main process.
        checked = rec["backend"] or rec["main"]
        bad = [item for item in checked if not _proxy_matches_port(item["proxy"], expected_port)
               and not _covered_by_network(item, covered)]
        if not bad:
            continue
        observed = next((item["proxy"] for item in bad if item["proxy"]), "")
        reason = "mismatch" if observed else "missing"
        wrapper_warning = _inspect_wrapper_conflict(
            app.id, expected_port, user_dir=user_dir, system_dirs=system_dirs
        )
        if reason == "missing":
            summary = f"{app.label} 未继承代理环境变量（可能启动早于 Ferry 或未通过托管入口启动）"
        else:
            summary = f"{app.label} 当前代理指向 {observed}，与 Ferry 端口 {expected_port} 不一致"
        if wrapper_warning:
            summary += f"；{wrapper_warning}"
        issues.append({
            "app_id": app.id,
            "label": app.label,
            "reason": reason,
            "current_proxy": observed,
            "expected_port": expected_port,
            "main_pids": sorted({item["pid"] for item in rec["main"]}),
            "backend_pids": sorted({item["pid"] for item in rec["backend"]}),
            "wrapper_warning": wrapper_warning,
            "summary": summary,
        })
    return issues


def resolve_launch_command(app_id, *, user_dir=None, system_dirs=None):
    """Resolve the clean command argv to launch a managed desktop app."""
    app = APPS_BY_ID.get(app_id)
    if app is None:
        return []
    if user_dir is None or system_dirs is None:
        try:
            default_user, default_sys = _desktop_dirs()
            user_dir = default_user if user_dir is None else user_dir
            system_dirs = default_sys if system_dirs is None else system_dirs
        except Exception:
            return list(app.fallback_cmd)

    prefix = exec_prefix()
    candidates = []
    seen = set()
    for directory in [user_dir, *system_dirs]:
        if not directory.is_dir():
            continue
        for file in sorted(directory.glob("*.desktop")):
            if file.name in seen or not _stem_matches(app_id, file.stem):
                continue
            seen.add(file.name)
            candidates.append(file)

    for file in candidates:
        try:
            raw = file.read_text(encoding="utf-8")
            name_val = ""
            exec_val = ""
            no_display = False
            in_main = False
            for line in raw.splitlines():
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    in_main = stripped == "[Desktop Entry]"
                    continue
                if not in_main or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()
                if key == "Name":
                    name_val = val
                elif key == "Exec":
                    exec_val = val
                elif key == "NoDisplay":
                    no_display = val.lower() == "true"
            if no_display or name_val.casefold() not in app.names or not exec_val:
                continue
            cleaned = _strip_prefix(exec_val, prefix).strip()
            parts = [tok for tok in shlex.split(cleaned) if tok not in _FIELD_CODES]
            if parts:
                return parts
        except (OSError, ValueError):
            continue
    return list(app.fallback_cmd)


def restart_client(app_id, *, expected_port=None, proc_root=Path("/proc"), wait_seconds=8.0,
                   user_dir=None, system_dirs=None):
    """Gracefully terminate a mismatched running AI desktop client and relaunch it with Ferry proxy."""
    app = APPS_BY_ID.get(app_id)
    if app is None:
        raise ValueError(f"未知的桌面客户端：{app_id}")
    if expected_port is None:
        import subscription
        expected_port = subscription.proxy_port()
    expected_port = int(expected_port)

    # Ensure launchers are wrapped so subsequent Dock launches also inherit Ferry proxy.
    try:
        if user_dir is not None and system_dirs is not None:
            sync_entries(user_dir, system_dirs, True)
        else:
            sync()
    except Exception:
        pass

    wrapper_warning = _inspect_wrapper_conflict(
        app_id, expected_port, user_dir=user_dir, system_dirs=system_dirs
    )
    if wrapper_warning:
        raise RuntimeError(f"无法自动修复 {app.label}：{wrapper_warning}。请先移除该脚本中的硬编码代理端口后再重启。")

    cmd = resolve_launch_command(app_id, user_dir=user_dir, system_dirs=system_dirs)
    if not cmd:
        raise RuntimeError(f"未找到 {app.label} 的启动命令。")

    # Collect currently running main/backend PIDs for this app.
    current_uid = os.getuid()
    main_pids = set()
    backend_pids = set()
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                if entry.stat().st_uid != current_uid:
                    continue
                raw_cmd = (entry / "cmdline").read_bytes()
                if not raw_cmd:
                    continue
                cmdline = [part.decode("utf-8", errors="replace") for part in raw_cmd.split(b"\0") if part]
                raw_env = (entry / "environ").read_bytes()
            except OSError:
                continue
            classified = _classify_process(cmdline, _parse_environ_bytes(raw_env))
            if classified == (app_id, "main"):
                main_pids.add(pid)
            elif classified == (app_id, "backend"):
                backend_pids.add(pid)

    def _alive(pids):
        return {p for p in pids if (proc_root / str(p)).exists()}

    # Ask main processes to exit cleanly first; if only backends exist, signal them directly.
    targets = main_pids or backend_pids
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError as err:
            raise RuntimeError(f"无权限关闭 {app.label} 进程 (PID {pid})。") from err

    deadline = time.monotonic() + max(0.2, float(wait_seconds))
    all_pids = main_pids | backend_pids
    while time.monotonic() < deadline and _alive(targets):
        time.sleep(0.1)

    # Terminate any remaining backend helpers left behind after main exit (e.g. OTEL telemetry flushers).
    lingering = _alive(backend_pids)
    for pid in lingering:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if lingering:
        grace = time.monotonic() + 2.0
        while time.monotonic() < grace and _alive(lingering):
            time.sleep(0.1)
    stuck_backends = _alive(backend_pids) if not _alive(main_pids) else set()
    for pid in stuck_backends:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    if stuck_backends:
        kill_grace = time.monotonic() + 1.0
        while time.monotonic() < kill_grace and _alive(stuck_backends):
            time.sleep(0.05)

    still_running = _alive(main_pids) or _alive(backend_pids)
    if still_running:
        raise RuntimeError(f"{app.label} 未在 {int(wait_seconds)} 秒内退出，请手动关闭后重新打开。")

    env = proxy_environment(port=expected_port, base_env=os.environ, require_active=False)
    try:
        subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as err:
        raise RuntimeError(f"重新启动 {app.label} 失败：{err}") from err
    return f"已使用 Ferry 代理（127.0.0.1:{expected_port}）重新启动 {app.label}。"


if __name__ == "__main__":
    if sys.argv[1:] == ["sync"]:
        sync()
    elif sys.argv[1:2] == ["launch"] and len(sys.argv) > 2:
        launch(sys.argv[2:])
    elif sys.argv[1:] == ["audit"]:
        for item in audit_running_clients():
            print(item["summary"])
    else:
        sys.exit(2)
