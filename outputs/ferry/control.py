"""Discover the active Clash Verge selector and switch using its own tray action."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode

import yaml

import platform_ops
from targets import PRESETS


class ControlError(RuntimeError):
    """A user-readable error that does not contain credentials or visited URLs."""


_APP_ID = "io.github.clash-verge-rev.clash-verge-rev"
_SPECIAL = {"direct", "reject", "rejectdrop", "pass", "compatible", "dns"}
_FAKE_IP = ipaddress.IPv4Network("198.18.0.0/15")
_METADATA = re.compile(
    r"https?://|(?:剩余流量|剩餘流量|距离下次重置|距離下次重置|套餐到期|防走失|请更新订阅|請更新訂閱|"
    r"官网地址|官網地址|订阅到期|訂閱到期)|^(?:流量重置|下次重置|到期时间|到期時間|"
    r"traffic left|traffic remaining|expire[sd]?\s*[:：]|subscription (?:expiry|expires))",
    re.IGNORECASE,
)
_TRAY_SUFFIX = re.compile(r"\s+\|\s*(?:[0-9.]+\s*ms|[-–—]+(?:ms)?|timeout|超时|超時)\s*$", re.I)
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _yaml(path):
    try:
        data = yaml.load(path.read_bytes(), Loader=_YAML_LOADER)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, ValueError, yaml.YAMLError):
        raise ControlError("无法读取有效的 Clash Verge 配置文件。") from None


def _data_dir():
    data = os.environ.get("XDG_DATA_HOME")
    return (Path(data) if data else Path.home() / ".local/share") / _APP_ID


def verge_configured():
    if platform_ops.IS_WINDOWS:
        return False
    return (_data_dir() / "clash-verge.yaml").is_file()


def source_prompt():
    if verge_configured():
        return "当前使用 Clash Verge 兼容模式，可导入自己的订阅。"
    return "请导入订阅以开始使用独立代理。"


def _signature(path):
    try:
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns
    except OSError:
        raise ControlError("扫描期间配置文件不可读。") from None


class _UnixClient(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def _get(path, endpoint):
    client = _UnixClient(path)
    try:
        client.request("GET", endpoint)
        result = client.getresponse()
        if result.status != 200:
            raise ControlError(f"Mihomo 控制器返回 HTTP {result.status}。")
        return json.loads(result.read())
    except (OSError, http.client.HTTPException, ValueError):
        raise ControlError("无法读取本机 Mihomo 控制器。") from None
    finally:
        client.close()


def _controller(root, config):
    candidates = [Path(f"/run/clash-verge-service/users/{os.getuid()}/verge-mihomo.sock")]
    configured = config.get("external-controller-unix")
    if isinstance(configured, str) and configured:
        candidates.append(Path(configured))
    candidates.append(root / "verge-mihomo.sock")
    for path in dict.fromkeys(candidates):
        if not path.is_socket():
            continue
        try:
            configuration = _get(path, "/configs")
            if isinstance(configuration, dict) and "mode" in configuration:
                return path, configuration
        except ControlError:
            continue
    raise ControlError("找不到可读取的 Clash Verge 本机 Unix 控制器。")


@dataclass(frozen=True)
class ClashSource:
    key: str
    name: str
    active: bool
    url: str = field(repr=False)
    cache: Path | None = field(repr=False)


def clash_sources():
    root = _data_dir()
    profiles = _yaml(root / "profiles.yaml")
    sources = {}
    for item in profiles.get("items") or []:
        if not isinstance(item, dict) or item.get("type") != "remote":
            continue
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        key = hashlib.sha256(url.encode()).hexdigest()
        active = item.get("uid") is not None and item["uid"] == profiles.get("current")
        if key in sources and not active:
            continue
        name = item.get("name")
        if (not isinstance(name, str) or not name.strip() or not name.isprintable()
                or re.search(r"://|[?&=]", name)):
            name = f"Clash 订阅 {len(sources)+1}"
        filename = item.get("file")
        cache = None
        if isinstance(filename, str) and filename == Path(filename).name and filename not in ("", ".", ".."):
            directory = (root / "profiles").resolve()
            candidate = (directory / filename).resolve()
            if candidate.parent == directory and candidate.is_file():
                cache = candidate
        sources[key] = ClashSource(key, name.strip()[:40], active, url, cache)
    return sorted(sources.values(), key=lambda source: not source.active)


def active_subscription_url():
    for source in clash_sources():
        if source.active:
            return source.url
    raise ControlError("当前 Clash 配置没有可导入的远程订阅链接。")


def _profile(root):
    data = _yaml(root / "profiles.yaml")
    current = data.get("current")
    matches = [item for item in (data.get("items") or [])
               if isinstance(item, dict) and item.get("uid") == current]
    if not current or len(matches) != 1:
        raise ControlError("无法唯一识别 Clash Verge 当前订阅。")
    selected = {s["name"]: s["now"] for s in (matches[0].get("selected") or [])
                if isinstance(s, dict) and isinstance(s.get("name"), str)
                and isinstance(s.get("now"), str)}
    return current, selected


def _host_rule(rules, host):
    """Prove the first matching policy, without guessing at unsupported rules.

    For rules based on destination geography/IP a fresh test can resolve the
    ambiguity. A synthetic curl cannot stand in for an application-specific rule.
    """
    possible = set()
    caller_sensitive = set()
    independent = {"ipcidr", "ipcidr6", "geoip", "geosite", "domainregex",
                   "domainwildcard", "dstports", "dstport", "ipasn"}
    for rule in rules:
        if (rule.get("extra") or {}).get("disabled"):
            continue
        kind = rule.get("type", "").lower()
        pattern = rule.get("payload", "").lower().rstrip(".")
        policy = rule.get("proxy")
        if kind == "domain" and pattern != host:
            continue
        if kind == "domainsuffix" and host != pattern and not host.endswith("." + pattern):
            continue
        if kind == "domainkeyword" and pattern not in host:
            continue
        if kind in {"domain", "domainsuffix", "domainkeyword", "match"}:
            possible.add(policy)
            if len(possible) == 1:
                return policy, True
            return None, not caller_sensitive
        possible.add(policy)
        if kind not in independent:
            caller_sensitive.add(policy)
    return None, False


def _ingresses(runtime):
    ingress = {}
    port = runtime.get("mixed-port") or runtime.get("port")
    if port:
        ingress["proxy"] = ["--noproxy", "", "--proxy", f"http://127.0.0.1:{int(port)}"]
    elif runtime.get("socks-port"):
        ingress["proxy"] = ["--noproxy", "", "--proxy", f"socks5h://127.0.0.1:{int(runtime['socks-port'])}"]
    if (runtime.get("tun") or {}).get("enable"):
        ingress["tun"] = ["--noproxy", "*"]
    return ingress


def _host(connection):
    meta = connection.get("metadata", {})
    if str(meta.get("destinationPort", 443)) != "443":
        return ""
    return (meta.get("host") or meta.get("sniffHost") or "").lower().rstrip(".")


def _capture_routes(sock, missing, ingresses):
    """Identify only our fresh anonymous probes in the *production* core."""
    found = {}
    if not missing:
        return found
    with contextlib.ExitStack() as stack:
        before = {c.get("id") for c in _get(sock, "/connections").get("connections", [])}
        ports = {}
        processes = {}
        with contextlib.ExitStack() as reservations:
            for key in missing:
                reservation = reservations.enter_context(socket.socket())
                reservation.bind(("127.0.0.1", 0))
                ports[key] = str(reservation.getsockname()[1])
        for host, via in missing:
            key = (host, via)
            args = [platform_ops.curl_bin(), "-q", "-sS", "--head", "--http1.1", "--max-time", "4",
                    "--connect-timeout", "3", "--local-port", ports[key], *ingresses[via],
                    "-o", os.devnull, f"https://{host}/"]
            try:
                proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, **platform_ops.popen_kwargs())
            except OSError:
                raise ControlError("无法启动用于核实目标分流的 curl。") from None
            stack.callback(_stop_probe, proc)
            processes[key] = proc
        by_source = {(host, port): (host, via) for (host, via), port in ports.items()}
        deadline = time.monotonic() + 4.2
        while time.monotonic() < deadline:
            for c in _get(sock, "/connections").get("connections", []):
                if c.get("id") in before:
                    continue
                meta = c.get("metadata", {})
                key = by_source.get((_host(c), str(meta.get("sourcePort", ""))))
                chain = c.get("chains") or []
                if key and chain:
                    found[key] = chain[-1]
            if all(key in found or proc.poll() is not None for key, proc in processes.items()):
                break
            time.sleep(.05)
    return found


def _stop_probe(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _choose_group(sock, proxies, runtime, requested, preset):
    mode = runtime.get("mode", "").lower()
    if mode not in ("global", "rule"):
        raise ControlError("Clash 当前没有使用规则或全局代理模式。")
    if mode == "global":
        if requested and requested != "GLOBAL":
            raise ControlError("全局代理模式仅接受 GLOBAL 选择器。")
        if proxies.get("GLOBAL", {}).get("type") != "Selector":
            raise ControlError("全局代理选择器不可用。")
        return "GLOBAL"

    hosts = {h.lower().rstrip(".") for h in PRESETS[preset].hosts}
    live = _get(sock, "/connections").get("connections", [])
    rules = _get(sock, "/rules").get("rules", [])
    ingresses = _ingresses(runtime)
    groups = set()
    missing = set()
    for host in hosts:
        proven, can_probe = _host_rule(rules, host)
        observed_via = set()
        for c in live:
            if _host(c) != host or not c.get("chains"):
                continue
            groups.add(c["chains"][-1])
            inbound = c["metadata"].get("type", "").lower()
            if inbound == "tun":
                observed_via.add("tun")
            elif inbound in {"http", "https", "httpconnect", "socks4", "socks5"}:
                observed_via.add("proxy")
        if proven is not None:
            groups.add(proven)
        elif not can_probe or not ingresses:
            raise ControlError(f"无法核实 {host} 的当前分流，规则可能区分应用或用户；保留当前节点。")
        else:
            missing.update((host, via) for via in ingresses if via not in observed_via)

    captured = _capture_routes(sock, missing, ingresses)
    if missing - captured.keys():
        host, _ = sorted(missing - captured.keys())[0]
        raise ControlError(f"未能从 Clash 核实 {host} 的当前分流；请检查系统代理或 TUN 后重试。")
    groups.update(captured.values())
    if len(groups) != 1:
        raise ControlError("所选 AI 的服务或接入路径分流到不同策略，无法用一次节点切换同时优化。")
    chosen = groups.pop()
    selector = proxies.get(chosen, {})
    if selector.get("type") != "Selector" or not selector.get("all") or chosen == "GLOBAL":
        raise ControlError("所选 AI 的实际路由为直连、固定出口或不可手动选择的策略。")
    if requested and chosen != requested:
        raise ControlError("所选 AI 的实际策略组已发生变化，取消本次切换。")
    return chosen


def _uplink(config):
    if platform_ops.IS_WINDOWS:
        iface, _ = platform_ops.win_uplink_and_dns()
        if iface:
            return iface
        raise ControlError("无法识别可用于独立探测的出口网卡。")
    tun = (config.get("tun") or {}).get("device")
    configured = config.get("interface-name")
    if configured and configured.lower() != "auto":
        if configured not in ("lo", tun) and (Path("/sys/class/net") / configured).exists():
            return configured
        raise ControlError("Clash 指定的出口网卡不可用。")
    for family in ("-4", "-6"):
        try:
            raw = subprocess.check_output(["ip", "-j", family, "route", "show",
                                           "table", "main", "default"], timeout=3,
                                          stderr=subprocess.DEVNULL)
            routes = [r for r in json.loads(raw) if r.get("dev") not in (None, "lo", tun)
                      and not {"linkdown", "dead"}.intersection(r.get("flags", []))]
            if routes:
                return min(routes, key=lambda r: int(r.get("metric", 0)))["dev"]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    raise ControlError("无法识别可用于独立探测的出口网卡。")


def _add_specs(specs, entries, prefix="", suffix=""):
    for item in entries or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            name = prefix + item["name"] + suffix
            if name in specs:
                specs[name] = None
            else:
                specs[name] = {**item, "name": name}


def _raw_specs(root, config):
    specs, warnings, files = {}, [], []
    _add_specs(specs, config.get("proxies"))
    for provider in (config.get("proxy-providers") or {}).values():
        if not isinstance(provider, dict):
            continue
        override = provider.get("override") or {}
        if not isinstance(override, dict) or override.keys() - {"additional-prefix", "additional-suffix"}:
            warnings.append("供应商使用了独立探测尚不支持的配置覆写。")
            continue
        entries = provider.get("payload")
        if entries is None:
            value = provider.get("path")
            if not isinstance(value, str) or not value:
                warnings.append("供应商未提供可读取的本地节点缓存路径。")
                continue
            path = Path(value)
            if not path.is_absolute():
                path = root / path
            try:
                signature = _signature(path)
                entries = _yaml(path).get("proxies")
                if signature != _signature(path) or not isinstance(entries, list):
                    raise ControlError("缓存变更")
                files.append((path, signature))
            except ControlError:
                warnings.append("供应商缓存不可读取或格式无法识别。")
                continue
        if isinstance(entries, list):
            _add_specs(specs, entries, str(override.get("additional-prefix") or ""),
                       str(override.get("additional-suffix") or ""))
    return specs, tuple(dict.fromkeys(warnings)), tuple(files)


@dataclass(repr=False)
class RouteInventory:
    group: str
    current: str
    nodes: dict
    skipped: dict
    uplink: str
    profile_id: str
    socket_path: str
    preset: str
    warnings: tuple
    _root: Path = field(repr=False)
    _sources: tuple = field(repr=False)

    def resolve(self, host):
        """Resolve a relay against the running core, bypassing local TUN fake IPs."""
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            query = urlencode({"name": host, "type": "A"})
            answer = _get(self.socket_path, "/dns/query?" + query)
            choices = []
            for entry in answer.get("Answer") or []:
                if entry.get("type") == 1:
                    try:
                        choices.append(ipaddress.IPv4Address(entry.get("data")))
                    except ValueError:
                        pass
        else:
            choices = [addr]
        for addr in choices:
            if (addr.version == 4 and addr not in _FAKE_IP and not addr.is_unspecified
                    and not addr.is_multicast and not addr.is_loopback and not addr.is_link_local):
                return str(addr)
        raise ControlError("代理入口没有可独立探测的真实 IPv4 地址。")


def discover(group=None, *, preset="gemini"):
    if preset not in PRESETS:
        raise ControlError("未知的 AI 检测目标。")
    import subscription
    if subscription.enabled():
        return subscription.discover(preset)
    if not verge_configured():
        raise ControlError(source_prompt())
    root = _data_dir()
    main = root / "clash-verge.yaml"
    sig = _signature(main)
    config = _yaml(main)
    sock, runtime = _controller(root, config)
    profile_id, _ = _profile(root)
    proxies = _get(sock, "/proxies")["proxies"]
    chosen = _choose_group(sock, proxies, runtime, group, preset)
    selector = proxies[chosen]
    specs, warnings, files = _raw_specs(root, config)
    nodes, skipped = {}, {}
    meta = 0
    for name in selector.get("all") or []:
        item = proxies.get(name, {})
        if _METADATA.search(name):
            meta += 1
            skipped[f"订阅说明 #{meta}"] = "订阅信息占位项"
        elif "all" in item or item.get("type", "").lower() in _SPECIAL:
            skipped[name] = "策略组或内置动作"
        elif not item or not specs.get(name):
            skipped[name] = "未找到唯一且可用的本地节点配置"
        elif not specs[name].get("server") or not specs[name].get("port"):
            skipped[name] = "缺少可独立探测的入口"
        else:
            nodes[name] = specs[name]
    if sig != _signature(main):
        raise ControlError("订阅在发现线路时更新，请重新扫描。")
    if not nodes:
        raise ControlError("当前策略组没有可读取并独立测试的实际线路。")
    return RouteInventory(chosen, selector["now"], nodes, skipped, _uplink(runtime),
                          profile_id, str(sock), preset, warnings, root, ((main, sig),) + files)


def _group_state(inventory):
    endpoint = "/proxies/" + quote(inventory.group, safe="")
    return _get(inventory.socket_path, endpoint)


def current_choice(inventory):
    """Read the selected group member without exposing other activity."""
    import subscription
    if isinstance(inventory, subscription.Inventory):
        return subscription.current(inventory)
    profile, _ = _profile(inventory._root)
    if profile != inventory.profile_id:
        raise ControlError("当前订阅已经变化。")
    return _group_state(inventory)["now"]


def verify_active(inventory, target):
    """Return whether runtime and persisted selection agree for this profile."""
    profile, saved = _profile(inventory._root)
    return (profile == inventory.profile_id and saved.get(inventory.group) == target
            and _group_state(inventory).get("now") == target)


def _tray_action(group, target):
    try:
        import dbus
        bus = dbus.SessionBus()
        watch = bus.get_object("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher")
        items = dbus.Interface(watch, "org.freedesktop.DBus.Properties").Get(
            "org.kde.StatusNotifierWatcher", "RegisteredStatusNotifierItems", timeout=3)
        menus = [str(i) for i in items if "tray_app_clash_verge_rev_tray" in str(i)]
        if len(menus) != 1:
            raise ControlError("无法唯一找到 Clash Verge 托盘。")
        service, _, path = menus[0].partition("/")
        obj = bus.get_object(service, "/" + path + "/Menu")
        menu = dbus.Interface(obj, "com.canonical.dbusmenu")
        _, root = menu.GetLayout(0, -1, ["label", "enabled"], timeout=3)
        ids = []

        def visit(entry, parent=None):
            idx, props, children = entry
            label = str(props.get("label", ""))
            if parent == group and props.get("enabled", True):
                if label == target or _TRAY_SUFFIX.sub("", label).strip() == target:
                    ids.append(idx)
            for child in children:
                visit(child, label)

        visit(root)
        if len(ids) != 1:
            raise ControlError("订阅的目标节点在托盘菜单中无法唯一识别。")
        def dispatch():
            try:
                menu.Event(ids[0], "clicked", dbus.Int32(0, variant_level=1), dbus.UInt32(0), timeout=4)
            except dbus.exceptions.DBusException:
                raise ControlError("托盘切换命令结果未确认，请核对运行节点。") from None
        return dispatch
    except ImportError:
        raise ControlError("缺少 python3-dbus。") from None
    except dbus.exceptions.DBusException:
        raise ControlError("桌面托盘暂时不可用，未执行切换。") from None


def switch(inventory, target):
    """Switch only the scanned selector using the application's persistence path."""
    import subscription
    if isinstance(inventory, subscription.Inventory):
        return subscription.switch(inventory, target)
    if target not in inventory.nodes:
        raise ControlError("候选节点不在本轮扫描清单中。")
    action = _tray_action(inventory.group, target)
    profile, _ = _profile(inventory._root)
    if profile != inventory.profile_id or any(_signature(p) != sig for p, sig in inventory._sources):
        raise ControlError("扫描后订阅已变化，取消本次切换。")
    runtime = _get(inventory.socket_path, "/configs")
    groups = _get(inventory.socket_path, "/proxies")["proxies"]
    _choose_group(inventory.socket_path, groups, runtime, inventory.group, inventory.preset)
    state = _group_state(inventory)
    if state.get("type") != "Selector" or target not in state.get("all", []):
        raise ControlError("策略组或候选已变化，取消本次切换。")
    if state.get("now") != inventory.current:
        raise ControlError("扫描期间当前节点已变化，保留新的节点选择。")
    if target == inventory.current and verify_active(inventory, target):
        return
    action()
    for _ in range(35):
        if verify_active(inventory, target):
            return
        time.sleep(0.15)
    raise ControlError("节点切换后运行状态或订阅保存状态未能同时确认。")
