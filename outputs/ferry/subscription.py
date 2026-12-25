"""Private subscription storage and the independent loopback proxy instance."""
import contextlib
from datetime import date
import errno
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote
from urllib.request import urlopen

import yaml

import control
import desktop_routes
import core_runtime
import platform_ops
import singbox
import subscription_parser
from subscription_parser import (
    FIELDS, GROUP, GROUPS, MAX_BYTES, TYPES,
    load_subscription_yaml, nodes_before_yaml_error, normalize_websocket,
    parse, read_local, safe_options, subscription_usage,
)

DEFAULT_PORT = 8899
LEGACY_PORT = 17893
SERVICE_DOMAINS = {
    "gemini": ("gemini.google.com", "antigravity.google", "antigravity.google.com", "accounts.google.com",
               "daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com",
               "jetski-webchannel.googleapis.com", "oauth2.googleapis.com", "aicode.googleapis.com",
               "generativelanguage.googleapis.com"),
    "claude": ("claude.ai", "claude.com", "anthropic.com", "claudeusercontent.com"),
    "openai": ("chatgpt.com", "openai.com", "oaistatic.com", "oaiusercontent.com"),
}
UNIT = "ferry-proxy.service"
UPLINK_FILE = "uplink.json"


def directory():
    return platform_ops.default_state_dir() / "subscription"


def saved_port():
    try:
        port = json.loads((directory() / "port.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if type(port) is not int or not 1024 <= port <= 65535:
        raise control.ControlError("已保存的本地代理端口无效。")
    return port


def proxy_port():
    # An installed pre-upgrade core can still be serving its original port.
    if platform_ops.IS_WINDOWS:
        return saved_port() or DEFAULT_PORT
    return saved_port() or (LEGACY_PORT if enabled() else DEFAULT_PORT)


def choose_port(state):
    previous = saved_port()
    candidates = dict.fromkeys(p for p in (previous, DEFAULT_PORT, 9988, 8866) if p)
    # An OS-assigned TCP port might already be used by UDP. Try another in that case.
    for candidate in [*candidates, *([0] * 16)]:
        with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
            try:
                if not platform_ops.IS_WINDOWS:
                    tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                tcp.bind(("127.0.0.1", candidate))
                tcp.listen(1)
                port = tcp.getsockname()[1]
                if port == state.get("port"):  # sing-box's private controller
                    continue
                udp.bind(("127.0.0.1", port))
            except OSError as err:
                if (err.errno in (errno.EADDRINUSE, errno.EACCES)
                        or getattr(err, "winerror", None) in (10048, 10013)):
                    continue
                raise
            if port != previous:
                write_private("port.json", port)
            return port
    raise control.ControlError("无法为本地代理分配空闲端口。")


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextlib.contextmanager
def source_lock():
    with platform_ops.lock_file(private_dir(directory()) / "sources.lock"):
        yield


def sock_path():
    base = os.environ.get("XDG_RUNTIME_DIR")
    return private_dir(Path(base) / "ferry" if base else directory()) / "core.sock"


def load():
    try:
        data = json.loads((directory() / "source.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}

    if "sources" not in data:
        # Preserve the old selector name, node names and measurement history.
        data = {"id":data["id"], "sources":[dict(data, label="订阅 1", prefix=False)]}
    return pool(data["id"], data["sources"])


def source_enabled(src):
    """Return True when this subscription is manually enabled to participate in route selection."""
    return src.get("enabled", True) is not False


def source_unavailable_reason(src, now=None):
    """Return 'exhausted', 'expired', 'exhausted_expired', or '' from reported quota/expiry."""
    usage = src.get("usage")
    if not isinstance(usage, dict) or not usage:
        return ""
    now = time.time() if now is None else now
    exhausted = False
    total = usage.get("total")
    if isinstance(total, int) and total > 0:
        if "upload" in usage or "download" in usage:
            used = (usage.get("upload") or 0) + (usage.get("download") or 0)
            exhausted = used >= total
        elif isinstance(usage.get("remaining"), (int, float)):
            exhausted = usage["remaining"] <= 0
    elif isinstance(usage.get("remaining"), (int, float)):
        exhausted = usage["remaining"] <= 0
    expired = False
    expire = usage.get("expire")
    if isinstance(expire, int) and expire > 0:
        expired = now >= expire
    elif isinstance(usage.get("expires_on"), str) and usage["expires_on"]:
        expired = date.fromtimestamp(now).isoformat() > usage["expires_on"]
    if exhausted and expired:
        return "exhausted_expired"
    if exhausted:
        return "exhausted"
    if expired:
        return "expired"
    return ""


_UNAVAILABLE_LABELS = {
    "exhausted": "流量已用尽",
    "expired": "订阅已到期",
    "exhausted_expired": "流量已用尽且已到期",
    "disabled": "已手动暂停",
}


def source_status_note(doc, src):
    """Human-readable status note when a subscription is excluded or all sources are unavailable."""
    sid = src.get("id")
    excluded = doc.get("excluded", {})
    if sid in excluded:
        if excluded[sid] == "disabled":
            try:
                if general_follow() == desktop_routes.WEB_SOURCE_PREFIX + str(sid):
                    return "已暂停 AI 选线 · 当前正用于普通非大陆流量"
            except control.ControlError:
                pass
            return "已手动暂停 · 不参与 AI 选线与后台检测"
        label = _UNAVAILABLE_LABELS.get(excluded[sid], "订阅不可用")
        return f"{label} · 已自动暂停线路（恢复额度后更新即可纳入）"
    all_unavail = doc.get("all_unavailable", {})
    if sid in all_unavail:
        label = _UNAVAILABLE_LABELS.get(all_unavail[sid], "订阅不可用")
        return f"{label} · 当前无其他可用订阅，暂保留线路"
    return ""


def all_proxy_nodes(doc):
    """Return AI-active nodes plus any nodes kept for decoupled general-traffic routing."""
    return list(doc.get("nodes", [])) + list(doc.get("extra_web_nodes", []))


def pool(identity, sources, *, now=None):
    """Keep existing aliases stable even when two providers use the same name.

    Sources manually disabled by the user or whose reported quota is exhausted
    / subscription has expired are excluded from active routing and probing
    while at least one other source remains available.
    """
    occupied = set()
    owners = {}
    web_owners = {}
    nodes = []
    extra_web_nodes = []
    for src in sources:
        saved = src.get("aliases", {})
        src["aliases"] = {n["name"]:saved[n["name"]] for n in src["nodes"] if n["name"] in saved}
        occupied.update(src["aliases"].values())
    disabled = {src["id"]: "disabled" for src in sources if not source_enabled(src)}
    unavailable = {}
    for src in sources:
        if src["id"] in disabled:
            continue
        reason = source_unavailable_reason(src, now=now)
        if reason:
            unavailable[src["id"]] = reason
    enabled_sources = [src for src in sources if src["id"] not in disabled]
    if enabled_sources:
        has_active = any(src["id"] not in unavailable for src in enabled_sources)
        excluded = dict(disabled)
        if has_active:
            excluded.update(unavailable)
            all_unavailable = {}
        else:
            all_unavailable = dict(unavailable)
    else:
        excluded = {}
        all_unavailable = dict(disabled)
    for src in sources:
        active = src["id"] not in excluded
        web_only = (not active and excluded.get(src["id"]) == "disabled"
                    and not source_unavailable_reason(src, now=now))
        for node in src["nodes"]:
            name = node["name"]
            alias = src["aliases"].get(name)
            if alias is None:
                stem = f"【{src['label']}】{name}" if src["prefix"] else name
                alias = stem
                suffix = 2
                while alias in occupied:
                    alias = f"{stem} ({suffix})"
                    suffix += 1
                occupied.add(alias)
                src["aliases"][name] = alias
            if active:
                nodes.append(dict(node, name=alias))
                owners[alias] = src["id"]
                web_owners[alias] = src["id"]
            elif web_only:
                extra_web_nodes.append(dict(node, name=alias))
                web_owners[alias] = src["id"]
    return {"id":identity, "sources":sources, "nodes":nodes, "owners":owners,
            "extra_web_nodes":extra_web_nodes, "web_owners":web_owners,
            "excluded":excluded, "all_unavailable":all_unavailable,
            "skipped":sum(src.get("skipped",0) for src in sources)}


def save(data):
    if "sources" in data:
        data = {"version":2, "id":data["id"], "sources":data["sources"]}
    root = private_dir(directory())
    platform_ops.atomic_write_json(root / "source.json", data, ensure_ascii=False, allow_nan=False)


def enabled():
    return (directory() / "source.json").is_file()


def power_settings():
    try:
        return json.loads((directory() / "power.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}  # Existing active installations predate the power switch.


def stopped():
    return power_settings().get("enabled") is False


def require_running():
    if stopped():
        raise control.ControlError("请先启动代理。")


def _local_proxy_url():
    if enabled() and not stopped():
        try:
            return f"http://127.0.0.1:{proxy_port()}"
        except control.ControlError:
            return None
    return None


def download(url, *, usage=None):
    return subscription_parser.download(url, usage=usage, open_fn=urlopen, local_proxy=_local_proxy_url)


def dns_servers(iface):
    if platform_ops.IS_WINDOWS:
        _, dns = platform_ops.win_uplink_and_dns()
        return dns
    v4, v6 = [], []
    try:
        result = subprocess.check_output(["resolvectl", "dns", iface], timeout=3, text=True,
                                         stderr=subprocess.DEVNULL)
        for server in result.partition(":")[2].split():
            try:
                addr = ipaddress.ip_address(server.split("%", 1)[0])
            except ValueError:
                continue
            if addr.is_loopback or addr.is_link_local:
                continue
            if addr.version == 4 and addr not in control._FAKE_IP:
                v4.append(str(addr))
            elif addr.version == 6:
                v6.append(str(addr))
    except (OSError, subprocess.SubprocessError):
        pass
    return v4 or v6


def current_uplink():
    if platform_ops.IS_WINDOWS:
        iface, dns = platform_ops.win_uplink_and_dns()
        if not iface:
            raise control.ControlError("无法识别可用于独立探测的出口网卡。")
        return {"interface": iface, "dns": dns}
    iface = control._uplink({})
    return {"interface": iface, "dns": dns_servers(iface)}


def saved_uplink():
    try:
        data = json.loads((directory() / UPLINK_FILE).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None
    if (isinstance(data, dict) and isinstance(data.get("interface"), str)
            and isinstance(data.get("dns"), list)):
        return data
    return None


def _mihomo_nameserver(addr, iface):
    host = f"[{addr}]" if ":" in addr else addr
    return f"{host}#{iface}" if iface else host


def ensure_controller_state(state=None):
    """On Windows (or sing-box), ensure a private loopback HTTP controller port + secret."""
    current = dict(state or engine_state())
    if current["name"] == "sing-box" or platform_ops.IS_WINDOWS:
        if not current.get("port") or not current.get("secret"):
            current.update(singbox.private_controller())
            write_engine(current)
    return current


def config(doc, uplink=None, state=None):
    info = uplink or current_uplink()
    iface = info["interface"]
    servers = [_mihomo_nameserver(addr, iface) for addr in info["dns"]]
    ai_names = [node["name"] for node in doc["nodes"]]
    proxy_nodes = all_proxy_nodes(doc)
    rules = [f"DOMAIN-SUFFIX,{domain},{GROUPS[service]}" for service, domains in SERVICE_DOMAINS.items()
             for domain in domains]
    cfg = {"mode": "rule", "mixed-port": proxy_port(), "allow-lan": False, "bind-address": "127.0.0.1",
           "log-level": "silent",
           "profile": {"store-selected": True}, "dns": {"enable": True, "enhanced-mode": "redir-host",
           "nameserver": servers or ["system"], "proxy-server-nameserver": servers or ["system"]},
           "tun": {"enable": False}, "proxies": proxy_nodes,
           "proxy-groups": [{"name": name, "type": "select", "proxies": ai_names} for name in GROUPS.values()],
           "rules": rules}
    if iface:
        cfg["interface-name"] = iface
    if platform_ops.IS_WINDOWS:
        ctrl = ensure_controller_state(state)
        cfg["external-controller"] = f"127.0.0.1:{ctrl['port']}"
        cfg["secret"] = ctrl["secret"]
    else:
        cfg["external-controller-unix"] = str(sock_path())
    return desktop_routes.mihomo(cfg, proxy_nodes, GROUPS, general_follow(), doc=doc, ai_names=ai_names)


def engine_state():
    try:
        return json.loads((directory() / "engine.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"name":"mihomo"}


def write_private(file_name, state):
    root = private_dir(directory())
    platform_ops.atomic_write_json(root / file_name, state, ensure_ascii=False, allow_nan=False)


def write_engine(state):
    write_private("engine.json", state)


def valid_general_follow(value):
    if not isinstance(value, str) or not value:
        return False
    if value in GROUPS or value == desktop_routes.WEB_LOW_COST:
        return True
    if value.startswith(desktop_routes.WEB_SOURCE_PREFIX) and len(value) > len(desktop_routes.WEB_SOURCE_PREFIX):
        return True
    if value.startswith(desktop_routes.WEB_NODE_PREFIX) and len(value) > len(desktop_routes.WEB_NODE_PREFIX):
        return True
    return False


def general_follow():
    try:
        value = json.loads((directory() / "follow.json").read_text(encoding="utf-8"))["preset"]
    except FileNotFoundError:
        return desktop_routes.DEFAULT_FOLLOW
    if not valid_general_follow(value):
        raise control.ControlError("普通流量的线路设置无效。")
    return value


def web_plan_for(doc, engine_name=None, follow=None):
    name = engine_name or engine_state()["name"]
    ai_eligible, _ = eligible_nodes(doc, name)
    ai_names = list(ai_eligible)
    extra = doc.get("extra_web_nodes", [])
    if name == "mihomo" or not extra:
        all_names = ai_names + [n["name"] for n in extra]
    else:
        supported, _ = singbox.convert(extra, "")
        all_names = ai_names + [b["tag"] for b in supported]
    return desktop_routes.web_plan(doc, ai_names, all_names, GROUPS,
                                   general_follow() if follow is None else follow)


def general_follow_options(doc=None):
    """Return ordered (key, label) choices for the non-China general traffic dropdown."""
    doc = load() if doc is None else doc
    items = [
        ("gemini", "跟随 Gemini"),
        ("claude", "跟随 Claude"),
        ("openai", "跟随 GPT / Codex"),
    ]
    if doc and doc.get("nodes"):
        items.append((desktop_routes.WEB_LOW_COST, "独立低倍率（自动优选）"))
        plan = web_plan_for(doc)
        for sid, label, _, _ in plan["source_groups"]:
            items.append((desktop_routes.WEB_SOURCE_PREFIX + sid, f"独立订阅：{label}"))
        items.append(("node", "指定单个节点"))
    return items


def general_follow_label(value, doc=None):
    """Human-readable confirmation message after changing general non-China traffic routing."""
    if value in GROUPS:
        from targets import PRESETS
        return f"非大陆流量已跟随 {PRESETS[value].title} 的当前线路。"
    if value == desktop_routes.WEB_LOW_COST:
        return "非大陆流量已切换为独立低倍率自动优选（与 AI 线路解耦）。"
    if isinstance(value, str) and value.startswith(desktop_routes.WEB_SOURCE_PREFIX):
        sid = value[len(desktop_routes.WEB_SOURCE_PREFIX):]
        doc = load() if doc is None else doc
        label = next((s["label"] for s in doc.get("sources", []) if s["id"] == sid), sid)
        return f"非大陆流量已切换至独立订阅「{label}」（自动优选，与 AI 线路解耦）。"
    if isinstance(value, str) and value.startswith(desktop_routes.WEB_NODE_PREFIX):
        node = value[len(desktop_routes.WEB_NODE_PREFIX):]
        return f"非大陆流量已固定使用节点「{node}」（与 AI 线路解耦）。"
    return "非大陆流量分流已更新。"


def runtime_env():
    env = os.environ.copy()
    # Mihomo restricts file-backed providers to its home or explicitly allowed directories.
    env["SAFE_PATHS"] = os.pathsep.join(filter(None, (env.get("SAFE_PATHS"), str(desktop_routes.RULE_DIR))))
    return env


def core_args(config_path, state=None, check=False):
    name = (state or engine_state())["name"]
    binary = core_runtime.binary(name)
    if name == "sing-box":
        return [binary, "check" if check else "run", "-D", str(directory()), "-c", str(config_path)]
    return [binary, "-d", str(directory()), "-f", str(config_path)] + (["-t"] if check else [])


def write_config(f, doc, state, uplink=None):
    info = uplink or current_uplink()
    if state["name"] == "sing-box":
        cfg = singbox.service(doc["nodes"], info["interface"], proxy_port(), GROUPS, SERVICE_DOMAINS,
                              state, directory(), info["dns"], general_follow(), doc=doc)
        json.dump(cfg, f)
    else:
        yaml.safe_dump(config(doc, info, state=state), f, allow_unicode=True)
    f.flush()
    return info


class _TempPath:
    def __init__(self, path):
        self.name = str(path)


@contextlib.contextmanager
def rendered_file(doc, state=None, uplink=None):
    state = ensure_controller_state(state) if platform_ops.IS_WINDOWS else (state or engine_state())
    fd, path = tempfile.mkstemp(dir=private_dir(directory()),
                                suffix=".json" if state["name"] == "sing-box" else ".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            write_config(f, doc, state, uplink=uplink)
        yield _TempPath(path)
    finally:
        Path(path).unlink(missing_ok=True)


def serve():
    doc = load()
    if not doc or stopped():
        return
    state = engine_state()
    choose_port(state)
    info = current_uplink()
    write_private(UPLINK_FILE, info)
    fd = os.memfd_create("ferry-proxy")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        write_config(f, doc, state, uplink=info)
        os.lseek(fd, 0, os.SEEK_SET)
        args = core_args(f"/proc/self/fd/{fd}", state)
        os.set_inheritable(fd, True)
        os.execve(args[0], args, runtime_env())


def reconcile_uplink():
    """Reload the active core when the host switches its default uplink or DNS."""
    if not enabled() or stopped():
        return False
    recorded = saved_uplink()
    if not recorded:
        return False
    live = current_uplink()
    if live == recorded:
        return False
    with source_lock():
        if not enabled() or stopped():
            return False
        recorded = saved_uplink()
        live = current_uplink()
        if not recorded or live == recorded:
            return False
        doc = load()
        if not doc:
            return False
        state = engine_state()
        try:
            previous = group_choices()
        except control.ControlError:
            previous = {}
        with rendered_file(doc, state, uplink=live) as f:
            check_file(f.name, state)
            if state["name"] == "sing-box" or not previous:
                systemctl("restart")
            else:
                api_put("/configs?force=true", {"path": f.name})
            wait_ready()
            restore_groups(doc, previous)
            write_private(UPLINK_FILE, live)
        return True


def confirm_listener(pid):
    # Mihomo can keep its controller running even if another program wins the
    # bind race. Let systemd retry startup unless this very core owns the listener.
    required = {"tcp", "udp"} if engine_state()["name"] == "mihomo" else {"tcp"}
    for _ in range(40):
        # ExecStartPost can run before the main process publishes its chosen port.
        port = proxy_port()
        expected = f"127.0.0.1:{port}"
        result = subprocess.run(["ss", "-Hlnptu4", f"sport = :{port}"], capture_output=True,
                                text=True, check=True, timeout=2)
        owned = {line.split()[0] for line in result.stdout.splitlines()
                 if expected in line.split() and f"pid={pid}," in line}
        if required <= owned:
            return
        time.sleep(.1)
    raise control.ControlError(f"内核未监听 127.0.0.1:{port}，将重新选择端口。")


def _uses_http_controller(state):
    return state["name"] == "sing-box" or (platform_ops.IS_WINDOWS and bool(state.get("port") and state.get("secret")))


def api_get(endpoint):
    state = engine_state()
    if _uses_http_controller(state):
        return singbox.request(state, "GET", endpoint)
    return control._get(sock_path(), endpoint)


def api_put(endpoint, body):
    state = engine_state()
    if _uses_http_controller(state):
        return singbox.request(state, "PUT", endpoint, body)
    client = control._UnixClient(sock_path())
    try:
        client.request("PUT", endpoint, json.dumps(body).encode(), {"Content-Type":"application/json"})
        res = client.getresponse()
        if res.status not in (200, 204):
            raise control.ControlError("独立代理没有接受本次更新。")
    except (OSError, http.client.HTTPException):
        raise control.ControlError("无法连接独立代理。") from None
    finally:
        client.close()


def api_delete(endpoint):
    state = engine_state()
    if _uses_http_controller(state):
        return singbox.request(state, "DELETE", endpoint)
    client = control._UnixClient(sock_path())
    try:
        client.request("DELETE", endpoint)
        res = client.getresponse()
        if res.status not in (200, 204, 404):
            raise control.ControlError("独立代理没有接受本次连接清理。")
        res.read()
    except (OSError, http.client.HTTPException):
        raise control.ControlError("无法连接独立代理。") from None
    finally:
        client.close()


def close_stale_connections(group, target):
    """Close active connections still pinned to an older egress under this selector."""
    try:
        payload = api_get("/connections")
    except control.ControlError:
        return 0
    closed = 0
    for conn in (payload.get("connections") or []) if isinstance(payload, dict) else []:
        cid = conn.get("id")
        chains = conn.get("chains") or ()
        if not cid or group not in chains or target in chains:
            continue
        try:
            api_delete("/connections/" + quote(str(cid), safe=""))
            closed += 1
        except control.ControlError:
            continue
    return closed


def systemctl(*args):
    if platform_ops.IS_WINDOWS:
        import win_supervisor
        sup = win_supervisor.get_supervisor()
        action = args[0] if args else ""
        if action == "disable":
            sup.stop_proxy()
        elif action == "restart":
            sup.restart_proxy()
        elif action in ("enable", "start"):
            if sup.runtime_state() != "running":
                sup.start_proxy()
        return
    try:
        subprocess.run(["systemctl", "--user", *args, UNIT], timeout=15, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise control.ControlError("独立代理服务操作失败，请检查用户服务。") from None


def wait_ready():
    for _ in range(35):
        try:
            group = api_get("/proxies/" + GROUP)
            if engine_state()["name"] == "sing-box" and group.get("now"):
                return group
            cfg = api_get("/configs")
            if cfg.get("mixed-port") == proxy_port() and group.get("now"):
                return group
        except control.ControlError:
            pass
        time.sleep(.12)
    raise control.ControlError(f"独立代理尚未就绪，当前本地端口为 {proxy_port()}。")


def source_by_name(doc, label):
    for src in doc.get("sources", []):
        if src["label"] == label:
            return src
    raise control.ControlError("订阅名称不存在，请查看订阅列表。")


def merge_source(sources, url, label, nodes, skipped, *, file_path=None, usage=None):
    key, value = ("path",file_path) if file_path is not None else ("url",url)
    existing = next((src for src in sources if src.get(key) == value), None)
    if existing and label and label.strip() != existing["label"]:
        raise control.ControlError("此来源已经添加，请从现有订阅更新。")
    existing_labels = {src["label"].casefold() for src in sources}
    if existing:
        label = existing["label"]
    elif not label or not label.strip():
        index = 1
        while f"订阅 {index}" in existing_labels:
            index += 1
        label = f"订阅 {index}"
    else:
        label = label.strip()
        if (len(label) > 40 or not label.isprintable() or "://" in label
                or label.casefold() in existing_labels):
            raise control.ControlError("请输入唯一的简短订阅名称（最多 40 个字符）。")
    identity = hashlib.sha256((Path(file_path).as_uri() if file_path else url).encode()).hexdigest()
    new = dict(existing or {}, id=identity, label=label, nodes=nodes,
               skipped=skipped, updated=time.time(), attempt=0,
               prefix=existing["prefix"] if existing else bool(sources))
    new[key] = value
    new.pop("refresh_error", None)
    if usage is not None:
        new["usage"] = usage
    entries = [new if src is existing else src for src in sources]
    if not existing:
        entries.append(new)
    return entries


def activate(url, label=None):
    url = subscription_parser.normalize_jms_url((url or "").strip())
    old = load()
    usage = {}
    nodes, skipped = download(url, usage=usage)
    entries = merge_source(old.get("sources", []), url, label, nodes, skipped, usage=usage)
    return apply_pool(old, pool(old.get("id", entries[0]["id"]), entries))


def activate_file(path, label=None):
    if not path:
        raise control.ControlError("请选择本地配置文件。")
    path = os.path.abspath(os.path.expanduser(path))
    old = load()
    usage = {}
    nodes, skipped = read_local(path, usage=usage)
    entries = merge_source(old.get("sources", []), None, label, nodes, skipped, file_path=path, usage=usage)
    return apply_pool(old, pool(old.get("id", entries[0]["id"]), entries))


def import_clash_sources(selected):
    catalog = control.clash_sources()
    wanted = set(selected)
    if not wanted or not wanted.issubset({s.key for s in catalog}):
        raise control.ControlError("Clash 订阅列表已变化，请重新选择。")
    old = load()
    entries = list(old.get("sources", []))
    warnings = []
    imported = 0
    for source in catalog:
        if source.key not in wanted:
            continue
        existing = next((s for s in entries if s["id"] == source.key), None)
        name = existing["label"] if existing else source.name
        labels = {s["label"].casefold() for s in entries}
        count = 2
        while not existing and name.casefold() in labels:
            name = f"{source.name[:32]} ({count})"
            count += 1
        cached_at = None
        usage = {}
        try:
            try:
                nodes, skipped = download(source.url, usage=usage)
            except (control.ControlError, ValueError, OSError):
                if existing or source.cache is None:
                    raise
                with source.cache.open("rb") as f:
                    nodes, skipped = parse(f.read(MAX_BYTES + 1), usage=usage)
                    cached_at = os.fstat(f.fileno()).st_mtime
            with rendered_file({"nodes":nodes}) as f:
                check_file(f.name)
            entries = merge_source(entries, source.url, name, nodes, skipped, usage=usage)
            if cached_at is not None:
                updated = next(s for s in entries if s["id"] == source.key)
                updated.update(updated=cached_at, attempt=time.time())
                warnings.append(f"{name} 使用 Clash 缓存")
            imported += 1
        except (control.ControlError, ValueError, OSError, subprocess.SubprocessError):
            warnings.append(name + (" 更新失败，沿用原有节点" if existing else " 未能导入"))
    if not imported:
        raise control.ControlError("；".join(warnings) or "未找到可导入的订阅。")
    doc = apply_pool(old, pool(old.get("id", entries[0]["id"]), entries))
    return doc, "；".join(warnings)


def check_file(path, state=None):
    result = subprocess.run(core_args(path, state, check=True), env=runtime_env(), timeout=20, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **platform_ops.popen_kwargs())
    if result.returncode:
        raise control.ControlError("所选内核无法加载这份订阅，已保留原线路。")


def apply_pool(old, doc):
    # A selector migration can reload the same pool while a metadata refresh
    # saves newer timestamps. Only an actual source mutation writes the pool.
    persist = old != doc
    if stopped() or (not old and not power_settings()):
        with rendered_file(doc) as f:
            check_file(f.name)
        if not old and not power_settings():
            write_private("power.json", {"enabled": False})
        if persist:
            save(doc)
        return doc
    previous = {}
    runtime = {}
    if old:
        try:
            runtime = api_get("/proxies")["proxies"]
        except control.ControlError:
            # A crashed/restarting core can leave a stale Unix socket. Allow
            # activation to start the service from the validated disk cache.
            runtime = {}
        previous = {name:runtime[name]["now"] for name in GROUPS.values() if name in runtime}
    live = current_uplink()
    with rendered_file(doc, uplink=live) as f:
        check_file(f.name)
        eligible, _ = eligible_nodes(doc, engine_state()["name"])
        plan = web_plan_for(doc)
        web_all = set(runtime.get(plan["tag"], {}).get("all", ()))
        runtime_matches = (len(previous) == len(GROUPS)
                           and plan["tag"] in runtime
                           and set(plan["members"]).issubset(web_all)
                           and all(set(runtime.get(g, {}).get("all", ())) == set(eligible) for g in GROUPS.values()))
        if (old and old["nodes"] == doc["nodes"]
                and old.get("extra_web_nodes") == doc.get("extra_web_nodes")
                and runtime_matches):
            systemctl("enable", "--now")
            wait_ready()
            if persist:
                save(doc)
            return doc
        try:
            if persist:
                save(doc)
            old_tag = desktop_routes.selector(all_proxy_nodes(old)) if old else ""
            if previous and (engine_state()["name"] == "sing-box" or old_tag not in runtime):
                systemctl("restart")
            elif previous:
                api_put("/configs?force=true", {"path":f.name})
            systemctl("enable", "--now")
            wait_ready()
            restore_groups(doc, previous)
            write_private(UPLINK_FILE, live)
        except Exception:
            if old:
                if persist:
                    save(old)
                systemctl("restart")
                wait_ready()
                restore_groups(old, previous)
            else:
                (directory() / "source.json").unlink(missing_ok=True)
                systemctl("disable", "--now")
            raise
    return doc


def _fallback_choice(preset, doc, eligible):
    """Choose the best surviving node when a group's prior selection was evicted."""
    try:
        import storage
        report = storage.read_json(storage.scoped_file("report", preset))
    except (OSError, ValueError, ImportError):
        report = {}
    if isinstance(report, dict):
        standby = report.get("standby")
        if standby in eligible:
            return standby
        table = report.get("table") or ()
        for row in table:
            name = row.get("name")
            if name in eligible and row.get("ready") and row.get("transport_level") != "high" and not row.get("error"):
                return name
        for row in table:
            name = row.get("name")
            if name in eligible and not row.get("error") and (row.get("samples") or 0) > 0:
                return name
    healthy_sources = {src["id"] for src in doc.get("sources", []) if not src.get("attempt")}
    owners = doc.get("owners", {})
    for name in eligible:
        if owners.get(name) in healthy_sources:
            return name
    return next(iter(eligible), None)


def restore_groups(doc, previous):
    runtime = api_get("/proxies")["proxies"]
    eligible, _ = eligible_nodes(doc, engine_state()["name"])
    for preset, group in GROUPS.items():
        state = runtime.get(group, {})
        if set(state.get("all", ())) != set(eligible):
            raise control.ControlError("独立代理节点与订阅不一致。")
        prior = previous.get(group)
        choice = prior if prior is not None else previous.get(GROUP)
        if choice in eligible:
            if choice != state.get("now"):
                api_put("/proxies/" + group, {"name":choice})
        elif prior is not None:
            fallback = _fallback_choice(preset, doc, eligible)
            if fallback and fallback != state.get("now"):
                api_put("/proxies/" + group, {"name":fallback})
            active = fallback or state.get("now")
            if active:
                close_stale_connections(group, active)


    plan = web_plan_for(doc)
    tag = plan["tag"]
    wanted = plan["target"]
    if runtime.get(tag, {}).get("now") != wanted:
        api_put("/proxies/" + tag, {"name":wanted})


def desktop_ready(follow=None):
    require_running()
    if not enabled():
        raise control.ControlError("请先导入自己的订阅。")
    doc = load()
    plan = web_plan_for(doc, follow=follow)
    tag = plan["tag"]
    wait_ready()
    groups = api_get("/proxies")["proxies"]
    if tag not in groups or plan["target"] not in set(groups[tag].get("all", ())):
        apply_pool(doc, doc)
    group = api_get("/proxies/" + tag)
    if not set(GROUPS.values()).issubset(set(group.get("all", ()))) or plan["target"] not in set(group.get("all", ())):
        raise control.ControlError("普通流量分流尚未就绪。")
    if follow is None:
        wanted = plan["target"]
        if group.get("now") != wanted:
            api_put("/proxies/" + tag, {"name":wanted})
    with socket.create_connection(("127.0.0.1", proxy_port()), timeout=2) as conn:
        conn.sendall(bytes((5,1,0)))
        with conn.makefile("rb") as reply:
            if reply.read(2) != bytes((5,0)):
                raise control.ControlError("本地代理尚未就绪。")
    return tag


def set_general_follow(preset):
    if not valid_general_follow(preset):
        raise control.ControlError("未知的普通流量线路。")
    doc = load()
    if not doc:
        raise control.ControlError("请先导入自己的订阅。")
    plan = web_plan_for(doc, follow=preset)
    if plan["effective"] != preset:
        raise control.ControlError("所选普通流量线路当前不可用，请重新选择。")
    tag = desktop_ready(follow=preset)
    endpoint = "/proxies/" + tag
    previous = api_get(endpoint)["now"]
    wanted = plan["target"]
    try:
        api_put(endpoint, {"name":wanted})
        if api_get(endpoint)["now"] != wanted:
            raise control.ControlError("代理未确认普通流量线路。")
        write_private("follow.json", {"preset":preset})
    except Exception:
        api_put(endpoint, {"name":previous})
        raise


def prepare_refresh(old, label=None, due_only=False):
    if not old:
        raise control.ControlError("请先添加订阅。")
    if label:
        source_by_name(old, label)
    now = time.time()
    updated = []
    errors = []
    touched = False
    try:
        active_follow = general_follow()
    except control.ControlError:
        active_follow = ""
    for src in old["sources"]:
        entry = src
        in_use = source_enabled(src) or active_follow == desktop_routes.WEB_SOURCE_PREFIX + str(src["id"])
        due = (in_use
               and ("usage" not in src or now - src["updated"] >= 6 * 3600)
               and now - src.get("attempt", 0) >= 900)
        if (label is None or src["label"] == label) and (not due_only or due):
            touched = True
            try:
                usage = {}
                if "path" in src:
                    nodes, skipped = read_local(src["path"], usage=usage)
                else:
                    nodes, skipped = download(src["url"], usage=usage)
                if nodes != src["nodes"]:
                    with rendered_file({"nodes":nodes}) as f:
                        check_file(f.name)
                entry = dict(src, nodes=nodes, skipped=skipped, usage=usage, updated=now, attempt=0)
                entry.pop("refresh_error", None)
            except (control.ControlError, OSError, ValueError, subprocess.SubprocessError) as err:
                reason = str(err) if isinstance(err, control.ControlError) else "未能读取或验证订阅。"
                entry = dict(src, attempt=now, refresh_error=reason)
                errors.append(reason)
        updated.append(entry)
    doc = pool(old["id"], updated) if touched else old
    failed = [src["label"] for src in updated if src.get("attempt") and (label is None or src["label"] == label)]
    message = ("、".join(failed) + " 更新失败，沿用缓存") if failed else ""
    error = message + "。" + errors[0] if errors and not due_only and (label or len(updated) == 1) else ""
    return doc, message, error


def refresh_warning(src):
    if not src.get("attempt"):
        return ""
    reason = src.get("refresh_error")
    return "更新失败，沿用缓存" + ("。" + reason if reason else "")


def commit_refresh(old, prepared):
    doc, message, error = prepared
    if doc["nodes"] != old["nodes"] or doc.get("extra_web_nodes") != old.get("extra_web_nodes"):
        apply_pool(old, doc)
    elif doc != old:
        save(doc)
    elif doc.get("excluded") and not stopped():
        # Handle time-based expiry crossing between refreshes while the live core
        # still serves nodes from a now-expired source.
        try:
            runtime = api_get("/proxies")["proxies"]
            eligible, _ = eligible_nodes(doc, engine_state()["name"])
            if any(set(runtime.get(g, {}).get("all", ())) != set(eligible) for g in GROUPS.values()):
                apply_pool(old, doc)
        except control.ControlError:
            pass
    if error:
        raise control.ControlError(error)
    return doc, message


def refresh_sources(label=None, due_only=False):
    with source_lock():
        old = load()
        return commit_refresh(old, prepare_refresh(old, label, due_only))


def refresh_if_due():
    try:
        _, warning = refresh_sources(due_only=True)
        return warning
    except (control.ControlError, OSError, ValueError, subprocess.SubprocessError):
        return "订阅更新未完成，沿用已保存的线路"


def set_source_enabled(label, is_enabled):
    old = load()
    if not old:
        raise control.ControlError("请先添加订阅。")
    target = source_by_name(old, label)
    want = bool(is_enabled)
    if source_enabled(target) == want:
        return old
    if not want and not any(s is not target and source_enabled(s) for s in old["sources"]):
        raise control.ControlError("至少需要保留一份参与选线的订阅；如需暂停代理请点击「停止代理」。")
    updated = [dict(s, enabled=want) if s is target else s for s in old["sources"]]
    doc = pool(old["id"], updated)
    if doc["nodes"] != old["nodes"]:
        return apply_pool(old, doc)
    save(doc)
    return doc


def remove_source(label=None):
    old = load()
    if not old:
        return {}
    if not label and len(old["sources"]) > 1:
        raise control.ControlError("请选择要移除的订阅。")
    removed = source_by_name(old, label) if label else old["sources"][0]
    remaining = [s for s in old["sources"] if s is not removed]
    if remaining:
        if not any(source_enabled(s) for s in remaining):
            remaining = [dict(remaining[0], enabled=True), *remaining[1:]]
        return apply_pool(old, pool(old["id"], remaining))
    deactivate()
    return {}


def deactivate():
    if not stopped():
        systemctl("disable", "--now")
        if platform_ops.IS_WINDOWS:
            import win_proxy
            win_proxy.direct(force=True)
        else:
            import system_proxy
            system_proxy.direct(force=True)
    (directory() / "source.json").unlink(missing_ok=True)
    (directory() / "engine.json").unlink(missing_ok=True)
    (directory() / UPLINK_FILE).unlink(missing_ok=True)
    if not control.verge_configured():
        write_private("power.json", {"enabled": False})


def eligible_nodes(doc, name):
    nodes = {n["name"]:n for n in doc["nodes"]}
    if name == "mihomo":
        return nodes, {}
    _, skipped = singbox.convert(doc["nodes"], "")
    return {k:v for k,v in nodes.items() if k not in skipped}, skipped


def profile_id(doc, engine):
    return "subscription-" + doc["id"] + ("-sing-box" if engine == "sing-box" else "")


def resolve_relay(host, iface, dns_servers=None):
    if platform_ops.IS_WINDOWS:
        servers = dns_servers
        if servers is None:
            saved = saved_uplink()
            servers = saved["dns"] if saved and saved.get("interface") == iface else None
        return platform_ops.win_resolve_host(host, servers)
    # Ask the physical link first, even when the desktop has a Fake-IP TUN.
    for flag, addr_cls in (("-4", ipaddress.IPv4Address), ("-6", ipaddress.IPv6Address)):
        try:
            answer = subprocess.check_output(["resolvectl", "--legend=no", flag, "-i", iface,
                                              "query", "--", host], timeout=4, stderr=subprocess.DEVNULL, text=True)
            for field in answer.split():
                try:
                    return str(addr_cls(field.split("%", 1)[0]))
                except ValueError:
                    continue
        except (OSError, subprocess.SubprocessError):
            pass
    infos = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    infos.sort(key=lambda item: item[0] != socket.AF_INET)
    return infos[0][4][0]


class Inventory(control.RouteInventory):
    def resolve(self, host):
        if self.engine == "sing-box" or platform_ops.IS_WINDOWS:
            return resolve_relay(host, self.uplink, getattr(self, "uplink_dns", None))
        return super().resolve(host)



def discover(preset):
    doc = load()
    selector = GROUPS[preset]
    try:
        group = api_get("/proxies/" + selector)
    except control.ControlError:
        # A previously installed core can still be running a one-group config.
        # Discovery is serialized with scans and config changes by route_tool.
        runtime = api_get("/proxies")["proxies"]
        if GROUP not in runtime or selector in runtime:
            raise
        apply_pool(doc, doc)
        group = api_get("/proxies/" + selector)
    engine = engine_state()["name"]
    nodes, skipped = eligible_nodes(doc, engine)
    if set(group["all"]) != set(nodes):
        all_aliases = {alias for src in doc["sources"] for alias in src.get("aliases", {}).values()}
        if doc.get("excluded") and set(group["all"]).issubset(all_aliases):
            with source_lock():
                doc = load()
                nodes, skipped = eligible_nodes(doc, engine)
                apply_pool(doc, doc)
            group = api_get("/proxies/" + selector)
        if set(group["all"]) != set(nodes):
            raise control.ControlError("独立代理正在更新，请稍后复测。")
    uplink_info = current_uplink() if platform_ops.IS_WINDOWS else None
    iface = uplink_info["interface"] if uplink_info else control._uplink({})
    inventory = Inventory(selector, group["now"], nodes, skipped, iface, profile_id(doc, engine),
                     str(sock_path()), preset, (), directory(), ())
    inventory.engine = engine
    if uplink_info:
        inventory.uplink_dns = uplink_info["dns"]
    inventory.owners = {n:doc["owners"][n] for n in nodes}
    inventory.source_labels = {s["id"]:s["label"] for s in doc["sources"]}
    return inventory


def group_choices():
    groups = api_get("/proxies")["proxies"]
    return {g:groups[g]["now"] for g in GROUPS.values() if g in groups}


def change_engine(doc, name, choices, selected=None, verify=None, replacements=None):
    require_running()
    old = engine_state()
    if old["name"] == name:
        return
    desired = {**choices, **(replacements or {})}
    if selected:
        group, node = selected
        desired[group] = node
    new = {"name": name}
    if name == "sing-box" or platform_ops.IS_WINDOWS:
        new.update(singbox.private_controller(), choices=desired)
    with rendered_file(doc, new) as f:
        check_file(f.name, new)
    write_engine(new)
    try:
        systemctl("restart")
        wait_ready()
        restore_groups(doc, desired)
        # Confirm that clients can negotiate SOCKS5 on the public mixed port.
        with socket.create_connection(("127.0.0.1", proxy_port()), timeout=2) as conn:
            conn.sendall(bytes((5, 1, 0)))
            with conn.makefile("rb") as reply:
                if reply.read(2) != bytes((5, 0)):
                    raise control.ControlError("新内核的本地代理未就绪。")
        if verify is not None and not verify():
            raise control.ControlError("新内核未通过实际代理入口复测。")
    except Exception as err:
        write_engine(old)
        try:
            systemctl("restart")
            wait_ready()
            restore_groups(doc, choices)
        except (RuntimeError, OSError, ValueError) as rollback:
            raise control.ControlError("已恢复原内核配置，但服务未能重新启动，请检查用户服务。") from rollback
        raise control.ControlError("新内核接管失败，已恢复原内核和线路。") from err


def current(inventory):
    doc = load()
    if not doc or inventory.profile_id != profile_id(doc, engine_state()["name"]):
        raise control.ControlError("订阅来源已变化。")
    return api_get("/proxies/" + inventory.group)["now"]


def switch(inventory, target, *, close_stale=False):
    if current(inventory) != inventory.current or target not in inventory.nodes:
        raise control.ControlError("独立代理选点已变化，请重新检测。")
    api_put("/proxies/" + inventory.group, {"name":target})
    if current(inventory) != target:
        raise control.ControlError("独立代理未确认切换。")
    if close_stale:
        close_stale_connections(inventory.group, target)


if __name__ == "__main__":
    if sys.argv[1:2] == ["confirm-port"]:
        if not enabled() or stopped():
            sys.exit(0)
        confirm_listener(int(sys.argv[2]))
    else:
        serve()
