"""Private subscription storage and the independent loopback Mihomo instance."""
import contextlib
from datetime import date
import errno
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import yaml

import control
import desktop_routes
import core_runtime
import singbox

DEFAULT_PORT = 8899
LEGACY_PORT = 17893
GROUP = "AI-ROUTE"
# Keep the legacy Gemini group name so its persisted choice survives upgrades.
GROUPS = {"gemini": GROUP, "claude": "AI-ROUTE-CLAUDE", "openai": "AI-ROUTE-GPT"}
SERVICE_DOMAINS = {
    "gemini": ("gemini.google.com", "daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com",
               "jetski-webchannel.googleapis.com", "oauth2.googleapis.com", "aicode.googleapis.com",
               "generativelanguage.googleapis.com"),
    "claude": ("claude.ai", "claude.com", "anthropic.com", "claudeusercontent.com"),
    "openai": ("chatgpt.com", "openai.com", "oaistatic.com", "oaiusercontent.com"),
}
UNIT = "gemini-route-proxy.service"
MAX_BYTES = 8 * 1024 * 1024
# Only import remote node descriptions. File-backed keys, helpers and top-level
# subscription directives must not become local Mihomo configuration.
TYPES = {"ss", "ssr", "vmess", "vless", "trojan", "hysteria2", "hysteria", "tuic",
         "http", "socks5", "snell", "anytls"}
FIELDS = set("""type name server port udp cipher password uuid alterId network tls servername
sni skip-cert-verify client-fingerprint fingerprint alpn flow encryption reality-opts ws-opts
grpc-opts http-opts h2-opts packet-encoding xudp username protocol protocol-param obfs
obfs-param obfs-password auth auth-str up down ports hop-interval obfs-opts version token
congestion-controller udp-relay-mode reduce-rtt plugin plugin-opts tfo ip-version""".split())


def directory():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base) / "gemini-route/subscription"


def saved_port():
    try:
        port = json.loads((directory() / "port.json").read_text())
    except FileNotFoundError:
        return None
    if type(port) is not int or not 1024 <= port <= 65535:
        raise control.ControlError("已保存的本地代理端口无效。")
    return port


def proxy_port():
    # An installed pre-upgrade core can still be serving its original port.
    return saved_port() or (LEGACY_PORT if enabled() else DEFAULT_PORT)


def choose_port(state):
    previous = saved_port()
    candidates = dict.fromkeys(p for p in (previous, DEFAULT_PORT, 9988, 8866) if p)
    # An OS-assigned TCP port might already be used by UDP. Try another in that case.
    for candidate in [*candidates, *([0] * 16)]:
        with socket.socket() as tcp, socket.socket(type=socket.SOCK_DGRAM) as udp:
            try:
                tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                tcp.bind(("127.0.0.1", candidate))
                tcp.listen(1)
                port = tcp.getsockname()[1]
                if port == state.get("port"):  # sing-box's private controller
                    continue
                udp.bind(("127.0.0.1", port))
            except OSError as err:
                if err.errno in (errno.EADDRINUSE, errno.EACCES):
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
    with (private_dir(directory()) / "sources.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def sock_path():
    base = os.environ.get("XDG_RUNTIME_DIR")
    return private_dir(Path(base) / "ai-route" if base else directory()) / "core.sock"


def load():
    try:
        data = json.loads((directory() / "source.json").read_text())
    except FileNotFoundError:
        return {}

    if "sources" not in data:
        # Preserve the old selector name, node names and measurement history.
        data = {"id":data["id"], "sources":[dict(data, label="订阅 1", prefix=False)]}
    return pool(data["id"], data["sources"])


def pool(identity, sources):
    """Keep existing aliases stable even when two providers use the same name."""
    occupied = set()
    owners = {}
    nodes = []
    for src in sources:
        saved = src.get("aliases", {})
        src["aliases"] = {n["name"]:saved[n["name"]] for n in src["nodes"] if n["name"] in saved}
        occupied.update(src["aliases"].values())
    for src in sources:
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
            nodes.append(dict(node, name=alias))
            owners[alias] = src["id"]
    return {"id":identity, "sources":sources, "nodes":nodes, "owners":owners,
            "skipped":sum(src.get("skipped",0) for src in sources)}


def save(data):
    if "sources" in data:
        data = {"version":2, "id":data["id"], "sources":data["sources"]}
    root = private_dir(directory())
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp, root / "source.json")
        finally:
            temp.unlink(missing_ok=True)


def enabled():
    return (directory() / "source.json").is_file()


def download(url, *, usage=None):
    if (len(url) > 8192 or urlsplit(url).scheme not in ("http", "https")
            or not urlsplit(url).hostname or any(c.isspace() for c in url)):
        raise control.ControlError("请输入完整的 HTTP 或 HTTPS 订阅链接。")
    try:
        request = Request(url, headers={"User-Agent": "clash.meta/ai-route", "Accept-Encoding": "identity"})
        with urlopen(request, timeout=15) as response:
            raw = response.read(MAX_BYTES + 1)
            userinfo = response.headers.get("Subscription-Userinfo", "")
    except HTTPError as err:
        with err:
            if err.code == 403:
                try:
                    reason = err.read(2048).strip().lower()
                except (OSError, http.client.HTTPException):
                    reason = b""
                if b"subscribe refresh is locked" in reason and b"unlock it in your dashboard" in reason:
                    raise control.ControlError("服务商已锁定订阅刷新（HTTP 403）。请到服务商的账户面板解锁后再更新。") from None
                raise control.ControlError("订阅服务器拒绝了下载请求（HTTP 403）。") from None
            raise control.ControlError(f"订阅服务器返回 HTTP {err.code}，下载失败。") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise control.ControlError("订阅下载失败，请检查链接、网络或订阅有效期。") from None
    return parse(raw, usage=usage, userinfo=userinfo)


def normalize_websocket(node):
    """Translate legacy Clash VMess websocket fields for the bundled core."""
    if (node.get("type") != "vmess" or node.get("network") != "ws"
            or not ("ws-path" in node or "ws-headers" in node)):
        return node
    result = dict(node)
    options = result.get("ws-opts", {})
    path = result.pop("ws-path", "")
    headers = result.pop("ws-headers", {})
    if not isinstance(options, dict) or not isinstance(path, str) or not isinstance(headers, dict):
        return node  # Unsupported legacy fields are rejected by the existing whitelist.
    result["ws-opts"] = {"path":path, "headers":headers, **options}
    return result


def load_subscription_yaml(raw):
    aliases = sum(isinstance(token, yaml.tokens.AliasToken)
                  for token in yaml.scan(raw, Loader=control._YAML_LOADER))
    if aliases > 10000:
        raise control.ControlError("订阅引用过多，请选择服务商提供的节点列表格式。")
    return yaml.load(raw, Loader=control._YAML_LOADER)


def nodes_before_yaml_error(raw):
    # Some feeds end midway through their rules. Only recover at a real root
    # key boundary, keeping earlier anchors and validating the entire node list.
    text = raw.decode("utf-8-sig")
    tokens = iter(yaml.scan(text, Loader=control._YAML_LOADER))
    found = False
    for token in tokens:
        if isinstance(token, yaml.tokens.KeyToken) and token.start_mark.column == 0:
            if found:
                return load_subscription_yaml(text[:token.start_mark.index])
            key = next(tokens, None)
            found = isinstance(key, yaml.tokens.ScalarToken) and key.value == "proxies"
    return None


def subscription_usage(userinfo, entries):
    info = {}
    for field in userinfo.split(";"):
        key, _, value = field.partition("=")
        key, value = key.strip().lower(), value.strip()
        if key in ("upload", "download", "total", "expire") and re.fullmatch(r"[0-9]{1,19}", value):
            number = int(value)
            if key == "expire" and number:
                try:
                    date.fromtimestamp(number)
                except (OSError, OverflowError, ValueError):
                    continue
            info[key] = number
    for item in entries:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or len(name) > 200:
            continue
        # Some providers publish expiry and remaining bytes as display-only node names.
        if "expire" not in info and "expires_on" not in info:
            match = re.search(r"(?:套餐到期|订阅到期|到期时间|訂閱到期|到期時間)\s*[:：]\s*(长期有效|長期有效|永久有效|\d{4}-\d\d-\d\d)", name)
            if match:
                value = match[1]
                if value in ("长期有效", "長期有效", "永久有效"):
                    info["expire"] = 0
                else:
                    try:
                        info["expires_on"] = date.fromisoformat(value).isoformat()
                    except ValueError:
                        pass
        if "remaining" not in info and not (info.get("total") and "upload" in info and "download" in info):
            match = re.search(r"(?:剩余流量|剩餘流量)\s*[:：]\s*(\d{1,12}(?:\.\d{1,6})?)\s*([KMGT]I?B|B)\b", name, re.I)
            if match:
                power = "BKMGT".index(match[2][0].upper())
                info["remaining"] = round(float(match[1]) * 1024**power)
    return info


def parse(raw, *, usage=None, userinfo=""):
    if len(raw) > MAX_BYTES:
        raise control.ControlError("订阅文件超过 8 MiB。")
    try:
        doc = load_subscription_yaml(raw)
    except (yaml.scanner.ScannerError, yaml.parser.ParserError) as error:
        try:
            doc = nodes_before_yaml_error(raw)
        except (yaml.YAMLError, UnicodeError, RecursionError):
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("proxies"), list):
            line = error.problem_mark.line + 1
            raise control.ControlError(f"订阅 YAML 第 {line} 行附近有语法错误，无法读取完整节点列表。") from None
    except (yaml.YAMLError, RecursionError, UnicodeError):
        doc = None
    entries = doc.get("proxies") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise control.ControlError("请选择含 proxies 节点列表的 Clash / Mihomo 配置。")
    if len(entries) > 4096:
        raise control.ControlError("单份订阅最多支持 4096 个节点。")
    nodes = {}
    skipped = 0
    for node in entries:
        if not isinstance(node, dict):
            skipped += 1
            continue
        node = normalize_websocket(node)
        name = node.get("name")
        allowed = (isinstance(name, str) and 0 < len(name) <= 200 and name.isprintable()
                   and not control._METADATA.search(name) and name.upper() not in
                   {*GROUPS.values(), "GLOBAL", "DIRECT", "REJECT", "PASS", "COMPATIBLE", "REJECT-DROP"}
                   and isinstance(node.get("type"), str) and node["type"] in TYPES and isinstance(node.get("server"), str)
                   and node["server"] and str(node.get("port", "")).isascii()
                   and str(node.get("port", "")).isdigit() and len(str(node["port"])) <= 5
                   and 0 < int(node["port"]) <= 65535)
        if not allowed or not node.keys() <= FIELDS or not safe_options(node, set()):
            skipped += 1
            continue
        if name in nodes:
            raise control.ControlError("订阅含重名节点，无法唯一识别线路。")
        nodes[name] = dict(node, port=int(node["port"]))
    if not nodes:
        raise control.ControlError("订阅没有可独立探测的受支持节点。")
    if usage is not None:
        usage.update(subscription_usage(userinfo, entries))
    return list(nodes.values()), skipped


def safe_options(value, seen, depth=0):
    if depth > 24:
        return False
    if isinstance(value, (dict, list)):
        if id(value) in seen:
            return False
        seen.add(id(value))
    if isinstance(value, dict):
        return all(isinstance(k, str) and k.lower() not in
                   {"path-to-client-cert", "ech-opts", "ech-config", "certificate", "private-key",
                    "ca", "ca-str", "client-cert", "client-key", "plugin-path", "restls-script", "script"}
                   and safe_options(v, seen, depth+1) for k, v in value.items())
    if isinstance(value, list):
        return all(safe_options(v, seen, depth+1) for v in value)
    return type(value) in (int, bool, str, float) or value is None


def dns_servers(iface):
    servers = []
    try:
        result = subprocess.check_output(["resolvectl", "dns", iface], timeout=3, text=True,
                                         stderr=subprocess.DEVNULL)
        for server in result.partition(":")[2].split():
            addr = ipaddress.ip_address(server)
            if addr.version == 4 and not addr.is_loopback and addr not in control._FAKE_IP:
                servers.append(str(addr))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return servers


def config(doc):
    iface = control._uplink({})
    servers = [f"{addr}#{iface}" for addr in dns_servers(iface)]
    names = [node["name"] for node in doc["nodes"]]
    rules = [f"DOMAIN-SUFFIX,{domain},{GROUPS[service]}" for service, domains in SERVICE_DOMAINS.items()
             for domain in domains]
    cfg = {"mode":"rule", "mixed-port":proxy_port(), "allow-lan":False, "bind-address":"127.0.0.1",
            "external-controller-unix":str(sock_path()), "log-level":"silent", "interface-name":iface,
            "profile":{"store-selected":True}, "dns":{"enable":True, "enhanced-mode":"redir-host",
            "nameserver":servers or ["system"], "proxy-server-nameserver":servers or ["system"]},
            "tun":{"enable":False}, "proxies":doc["nodes"],
            "proxy-groups":[{"name":name, "type":"select","proxies":names} for name in GROUPS.values()],
            "rules":rules}
    return desktop_routes.mihomo(cfg, doc["nodes"], GROUPS, general_follow())


def engine_state():
    try:
        return json.loads((directory() / "engine.json").read_text())
    except FileNotFoundError:
        return {"name":"mihomo"}


def write_private(file_name, state):
    with tempfile.NamedTemporaryFile(mode="w", dir=private_dir(directory()), delete=False) as f:
        try:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, directory() / file_name)
        finally:
            Path(f.name).unlink(missing_ok=True)


def write_engine(state):
    write_private("engine.json", state)


def general_follow():
    try:
        value = json.loads((directory() / "follow.json").read_text())["preset"]
    except FileNotFoundError:
        return desktop_routes.DEFAULT_FOLLOW
    if value not in GROUPS:
        raise control.ControlError("普通流量的线路设置无效。")
    return value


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


def write_config(f, doc, state):
    if state["name"] == "sing-box":
        iface = control._uplink({})
        cfg = singbox.service(doc["nodes"], iface, proxy_port(), GROUPS, SERVICE_DOMAINS, state, directory(), dns_servers(iface), general_follow())
        json.dump(cfg, f)
    else:
        yaml.safe_dump(config(doc), f, allow_unicode=True)
    f.flush()


def rendered_file(doc, state=None):
    state = state or engine_state()
    f = tempfile.NamedTemporaryFile(mode="w+", dir=private_dir(directory()),
                                    suffix=".json" if state["name"] == "sing-box" else ".yaml")
    try:
        write_config(f, doc, state)
        return f
    except BaseException:
        f.close()
        raise


def serve():
    doc = load()
    if not doc:
        return
    state = engine_state()
    choose_port(state)
    fd = os.memfd_create("ai-route-proxy")
    with os.fdopen(fd, "w") as f:
        write_config(f, doc, state)
        os.lseek(fd, 0, os.SEEK_SET)
        args = core_args(f"/proc/self/fd/{fd}", state)
        os.set_inheritable(fd, True)
        os.execve(args[0], args, runtime_env())


def confirm_listener(pid):
    # Mihomo can keep its controller running even if another program wins the
    # bind race. Let systemd retry startup unless this very core owns the listener.
    port = proxy_port()
    expected = f"127.0.0.1:{port}"
    required = {"tcp", "udp"} if engine_state()["name"] == "mihomo" else {"tcp"}
    for _ in range(40):
        result = subprocess.run(["ss", "-Hlnptu4", f"sport = :{port}"], capture_output=True,
                                text=True, check=True, timeout=2)
        owned = {line.split()[0] for line in result.stdout.splitlines()
                 if expected in line.split() and f"pid={pid}," in line}
        if required <= owned:
            return
        time.sleep(.1)
    raise control.ControlError(f"内核未监听 127.0.0.1:{port}，将重新选择端口。")


def api_get(endpoint):
    state = engine_state()
    if state["name"] == "sing-box":
        return singbox.request(state, "GET", endpoint)
    return control._get(sock_path(), endpoint)


def api_put(endpoint, body):
    state = engine_state()
    if state["name"] == "sing-box":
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


def systemctl(*args):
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
    url = (url or "").strip()
    old = load()
    usage = {}
    nodes, skipped = download(url, usage=usage)
    entries = merge_source(old.get("sources", []), url, label, nodes, skipped, usage=usage)
    return apply_pool(old, pool(old.get("id", entries[0]["id"]), entries))


def read_local(path, *, usage=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise control.ControlError("请选择普通的 YAML 配置文件。")
            return parse(stream.read(MAX_BYTES + 1), usage=usage)
    except OSError:
        raise control.ControlError("无法读取本地配置文件，请检查文件位置和读取权限。") from None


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
                            stderr=subprocess.DEVNULL)
    if result.returncode:
        raise control.ControlError("所选内核无法加载这份订阅，已保留原线路。")


def apply_pool(old, doc):
    # A selector migration can reload the same pool while a metadata refresh
    # saves newer timestamps. Only an actual source mutation writes the pool.
    persist = old != doc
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
    with rendered_file(doc) as f:
        check_file(f.name)
        if old and old["nodes"] == doc["nodes"] and len(previous) == len(GROUPS) and desktop_routes.selector(doc["nodes"]) in runtime:
            systemctl("enable", "--now")
            wait_ready()
            if persist:
                save(doc)
            return doc
        try:
            if persist:
                save(doc)
            if previous and (engine_state()["name"] == "sing-box" or desktop_routes.selector(old["nodes"]) not in runtime):
                systemctl("restart")
            elif previous:
                api_put("/configs?force=true", {"path":f.name})
            systemctl("enable", "--now")
            wait_ready()
            restore_groups(doc, previous)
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


def restore_groups(doc, previous):
    runtime = api_get("/proxies")["proxies"]
    eligible, _ = eligible_nodes(doc, engine_state()["name"])
    for group in GROUPS.values():
        state = runtime.get(group, {})
        if set(state.get("all", ())) != set(eligible):
            raise control.ControlError("独立代理节点与订阅不一致。")
        choice = previous.get(group, previous.get(GROUP))
        if choice in eligible and choice != state.get("now"):
            api_put("/proxies/" + group, {"name":choice})


    tag = desktop_routes.selector(doc["nodes"])
    wanted = GROUPS[general_follow()]
    if runtime.get(tag, {}).get("now") != wanted:
        api_put("/proxies/" + tag, {"name":wanted})


def desktop_ready():
    if not enabled():
        raise control.ControlError("请先导入自己的订阅。")
    doc = load()
    tag = desktop_routes.selector(doc["nodes"])
    wait_ready()
    groups = api_get("/proxies")["proxies"]
    if tag not in groups:
        apply_pool(doc, doc)
    group = api_get("/proxies/" + tag)
    if set(group.get("all", ())) != set(GROUPS.values()):
        raise control.ControlError("普通流量分流尚未就绪。")
    wanted = GROUPS[general_follow()]
    if group.get("now") != wanted:
        api_put("/proxies/" + tag, {"name":wanted})
    with socket.create_connection(("127.0.0.1", proxy_port()), timeout=2) as conn:
        conn.sendall(bytes((5,1,0)))
        with conn.makefile("rb") as reply:
            if reply.read(2) != bytes((5,0)):
                raise control.ControlError("本地代理尚未就绪。")
    return tag


def set_general_follow(preset):
    if preset not in GROUPS:
        raise control.ControlError("未知的普通流量线路。")
    tag = desktop_ready()
    endpoint = "/proxies/" + tag
    previous = api_get(endpoint)["now"]
    wanted = GROUPS[preset]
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
    for src in old["sources"]:
        entry = src
        due = ("usage" not in src or now - src["updated"] >= 6 * 3600) and now - src.get("attempt", 0) >= 900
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
    if doc["nodes"] != old["nodes"]:
        apply_pool(old, doc)
    elif doc != old:
        save(doc)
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


def remove_source(label=None):
    old = load()
    if not old:
        return {}
    if not label and len(old["sources"]) > 1:
        raise control.ControlError("请选择要移除的订阅。")
    removed = source_by_name(old, label) if label else old["sources"][0]
    remaining = [s for s in old["sources"] if s is not removed]
    if remaining:
        return apply_pool(old, pool(old["id"], remaining))
    deactivate()
    return {}


def launch_antigravity():
    executable = shutil.which("antigravity")
    if not executable:
        raise control.ControlError("找不到本机 Antigravity 启动程序。")
    if not enabled():
        raise control.ControlError("请先导入订阅。")
    wait_ready()
    env = os.environ.copy()
    proxy = f"http://127.0.0.1:{proxy_port()}"
    for key in ("http_proxy", "https_proxy", "all_proxy"):
        env[key] = env[key.upper()] = proxy
    bypass = ["localhost", "127.0.0.1", "::1"]
    env["NO_PROXY"] = env["no_proxy"] = ",".join(bypass)
    subprocess.Popen([executable, "--proxy-server=" + proxy], env=env, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def deactivate():
    import system_proxy
    system_proxy.restore()
    systemctl("disable", "--now")
    (directory() / "source.json").unlink(missing_ok=True)
    (directory() / "engine.json").unlink(missing_ok=True)


def eligible_nodes(doc, name):
    nodes = {n["name"]:n for n in doc["nodes"]}
    if name == "mihomo":
        return nodes, {}
    _, skipped = singbox.convert(doc["nodes"], "")
    return {k:v for k,v in nodes.items() if k not in skipped}, skipped


def profile_id(doc, engine):
    return "subscription-" + doc["id"] + ("-sing-box" if engine == "sing-box" else "")


def resolve_relay(host, iface):
    # Ask the physical link first, even when the desktop has a Fake-IP TUN.
    try:
        answer = subprocess.check_output(["resolvectl", "--legend=no", "-4", "-i", iface,
                                          "query", "--", host], timeout=4, stderr=subprocess.DEVNULL, text=True)
        for field in answer.split():
            try:
                return str(ipaddress.IPv4Address(field))
            except ValueError:
                continue
    except (OSError, subprocess.SubprocessError):
        pass
    return socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]


class Inventory(control.RouteInventory):
    def resolve(self, host):
        if self.engine == "sing-box":
            return resolve_relay(host, self.uplink)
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
        raise control.ControlError("独立代理正在更新，请稍后复测。")
    inventory = Inventory(selector, group["now"], nodes, skipped, control._uplink({}), profile_id(doc, engine),
                     str(sock_path()), preset, (), directory(), ())
    inventory.engine = engine
    inventory.owners = {n:doc["owners"][n] for n in nodes}
    inventory.source_labels = {s["id"]:s["label"] for s in doc["sources"]}
    return inventory


def group_choices():
    groups = api_get("/proxies")["proxies"]
    return {g:groups[g]["now"] for g in GROUPS.values() if g in groups}


def change_engine(doc, name, choices, selected=None, verify=None, replacements=None):
    old = engine_state()
    if old["name"] == name:
        return
    desired = {**choices, **(replacements or {})}
    if selected:
        group, node = selected
        desired[group] = node
    new = {"name":name}
    if name == "sing-box":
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


def switch(inventory, target):
    if current(inventory) != inventory.current or target not in inventory.nodes:
        raise control.ControlError("独立代理选点已变化，请重新检测。")
    api_put("/proxies/" + inventory.group, {"name":target})
    if current(inventory) != target:
        raise control.ControlError("独立代理未确认切换。")


if __name__ == "__main__":
    if sys.argv[1:2] == ["confirm-port"]:
        if not enabled():
            sys.exit(0)
        confirm_listener(int(sys.argv[2]))
        if (directory() / "desktop-proxy.json").is_file():
            import system_proxy
            try:
                system_proxy.sync_port()
            except (RuntimeError, ValueError, OSError) as err:
                print(f"本地代理已就绪，桌面端口未同步：{err}", file=sys.stderr)
    else:
        serve()
