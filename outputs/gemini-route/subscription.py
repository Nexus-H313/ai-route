"""Private subscription storage and the independent loopback Mihomo instance."""
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import yaml

import control
import core_runtime

PORT = 17893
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


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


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


def download(url):
    if (len(url) > 8192 or urlsplit(url).scheme not in ("http", "https")
            or not urlsplit(url).hostname or any(c.isspace() for c in url)):
        raise control.ControlError("请输入完整的 HTTP 或 HTTPS 订阅链接。")
    try:
        request = Request(url, headers={"User-Agent": "clash.meta/ai-route", "Accept-Encoding": "identity"})
        with urlopen(request, timeout=15) as response:
            raw = response.read(MAX_BYTES + 1)
    except (OSError, ValueError, http.client.HTTPException):
        raise control.ControlError("订阅下载失败，请检查链接、网络或订阅有效期。") from None
    return parse(raw)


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


def parse(raw):
    if len(raw) > MAX_BYTES:
        raise control.ControlError("订阅文件超过 8 MiB。")
    try:
        aliases = sum(isinstance(token, yaml.tokens.AliasToken)
                      for token in yaml.scan(raw, Loader=control._YAML_LOADER))
        if aliases > 10000:
            raise control.ControlError("订阅引用过多，请选择服务商提供的节点列表格式。")
        doc = yaml.load(raw, Loader=control._YAML_LOADER)
    except (yaml.YAMLError, RecursionError, UnicodeError):
        doc = None
    entries = doc.get("proxies") if isinstance(doc, dict) else None
    if not isinstance(entries, list):
        raise control.ControlError("请选择 Clash / Mihomo 格式的订阅链接，内容需要包含 proxies 节点列表。")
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


def config(doc):
    iface = control._uplink({})
    servers = []
    try:
        result = subprocess.check_output(["resolvectl", "dns", iface], timeout=3, text=True,
                                         stderr=subprocess.DEVNULL)
        for server in result.partition(":")[2].split():
            addr = ipaddress.ip_address(server)
            if addr.version == 4 and not addr.is_loopback and addr not in control._FAKE_IP:
                servers.append(f"{addr}#{iface}")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    names = [node["name"] for node in doc["nodes"]]
    rules = [f"DOMAIN-SUFFIX,{domain},{GROUPS[service]}" for service, domains in SERVICE_DOMAINS.items()
             for domain in domains]
    return {"mode":"rule", "mixed-port":PORT, "allow-lan":False, "bind-address":"127.0.0.1",
            "external-controller-unix":str(sock_path()), "log-level":"silent", "interface-name":iface,
            "profile":{"store-selected":True}, "dns":{"enable":True, "enhanced-mode":"redir-host",
            "nameserver":servers or ["system"], "proxy-server-nameserver":servers or ["system"]},
            "tun":{"enable":False}, "proxies":doc["nodes"],
            "proxy-groups":[{"name":name, "type":"select","proxies":names} for name in GROUPS.values()],
            "rules":rules + ["MATCH," + GROUP]}


def core_args(config_path):
    return [core_runtime.binary(), "-d", str(directory()), "-f", str(config_path)]


def rendered_file(doc):
    f = tempfile.NamedTemporaryFile(mode="w+", dir=private_dir(directory()), suffix=".yaml")
    try:
        yaml.safe_dump(config(doc), f, allow_unicode=True)
        f.flush()
        return f
    except BaseException:
        f.close()
        raise


def serve():
    doc = load()
    if not doc:
        return
    fd = os.memfd_create("ai-route-proxy")
    with os.fdopen(fd, "w") as f:
        yaml.safe_dump(config(doc), f, allow_unicode=True)
        f.flush()
        os.lseek(fd, 0, os.SEEK_SET)
        args = core_args(f"/proc/self/fd/{fd}")
        os.set_inheritable(fd, True)
        os.execv(args[0], args)


def api_put(endpoint, body):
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
            group = control._get(sock_path(), "/proxies/" + GROUP)
            cfg = control._get(sock_path(), "/configs")
            if cfg.get("mixed-port") == PORT and group.get("now"):
                return group
        except control.ControlError:
            pass
        time.sleep(.12)
    raise control.ControlError("独立代理启动失败，请检查本地端口 17893 是否已占用。")


def source_by_name(doc, label):
    for src in doc.get("sources", []):
        if src["label"] == label:
            return src
    raise control.ControlError("订阅名称不存在，请查看订阅列表。")


def merge_source(sources, url, label, nodes, skipped):
    existing = next((src for src in sources if src.get("url") == url), None)
    if existing and label and label.strip() != existing["label"]:
        raise control.ControlError("此链接已经添加，请从现有订阅更新。")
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
    identity = hashlib.sha256(url.encode()).hexdigest()
    new = dict(existing or {}, id=identity, url=url, label=label, nodes=nodes,
               skipped=skipped, updated=time.time(), attempt=0,
               prefix=existing["prefix"] if existing else bool(sources))
    entries = [new if src is existing else src for src in sources]
    if not existing:
        entries.append(new)
    return entries


def activate(url, label=None):
    url = (url or "").strip()
    old = load()
    entries = merge_source(old.get("sources", []), url, label, *download(url))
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
        try:
            try:
                nodes, skipped = download(source.url)
            except (control.ControlError, ValueError, OSError):
                if existing or source.cache is None:
                    raise
                with source.cache.open("rb") as f:
                    nodes, skipped = parse(f.read(MAX_BYTES + 1))
                    cached_at = os.fstat(f.fileno()).st_mtime
            with rendered_file({"nodes":nodes}) as f:
                check_file(f.name)
            entries = merge_source(entries, source.url, name, nodes, skipped)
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


def check_file(path):
    result = subprocess.run(core_args(path) + ["-t"], timeout=20, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    if result.returncode:
        raise control.ControlError("本机 Mihomo 无法加载这份订阅，已保留原线路。")


def apply_pool(old, doc):
    # Source mutations and scans share one process lock in route_tool.
    previous = {}
    if old and sock_path().is_socket():
        try:
            runtime = control._get(sock_path(), "/proxies")["proxies"]
        except control.ControlError:
            # A crashed/restarting core can leave a stale Unix socket. Allow
            # activation to start the service from the validated disk cache.
            runtime = {}
        previous = {name:runtime[name]["now"] for name in GROUPS.values() if name in runtime}
    with rendered_file(doc) as f:
        check_file(f.name)
        if old and old["nodes"] == doc["nodes"] and len(previous) == len(GROUPS):
            systemctl("enable", "--now")
            wait_ready()
            save(doc)
            return doc
        if not old:
            with socket.socket() as check:
                try:
                    check.bind(("127.0.0.1", PORT))
                except OSError:
                    raise control.ControlError("独立代理端口 17893 已被占用。") from None
        try:
            save(doc)
            if previous:
                api_put("/configs?force=true", {"path":f.name})
            systemctl("enable", "--now")
            wait_ready()
            restore_groups(doc, previous)
        except Exception:
            if old:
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
    runtime = control._get(sock_path(), "/proxies")["proxies"]
    for group in GROUPS.values():
        state = runtime.get(group, {})
        if set(state.get("all", ())) != set(doc["owners"]):
            raise control.ControlError("独立代理节点与订阅不一致。")
        choice = previous.get(group, previous.get(GROUP))
        if choice in doc["owners"] and choice != state.get("now"):
            api_put("/proxies/" + group, {"name":choice})


def refresh_sources(label=None, due_only=False):
    old = load()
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
        due = now - src["updated"] >= 6 * 3600 and now - src.get("attempt", 0) >= 900
        if (label is None or src["label"] == label) and (not due_only or due):
            touched = True
            try:
                nodes, skipped = download(src["url"])
                if nodes != src["nodes"]:
                    with rendered_file({"nodes":nodes}) as f:
                        check_file(f.name)
                entry = dict(src, nodes=nodes, skipped=skipped, updated=now, attempt=0)
            except (control.ControlError, OSError, ValueError, subprocess.SubprocessError) as err:
                entry = dict(src, attempt=now)
                errors.append(str(err) if isinstance(err,control.ControlError) else "更新失败。")
        updated.append(entry)
    if touched:
        doc = pool(old["id"], updated)
        if doc["nodes"] == old["nodes"]:
            save(doc)
        else:
            apply_pool(old, doc)
    else:
        doc = old
    failed = [src["label"] for src in updated if src.get("attempt")]
    message = ("、".join(failed) + " 更新失败，沿用缓存") if failed else ""
    if errors and not due_only and (label or len(updated) == 1):
        raise control.ControlError(message + "。" + errors[0])
    return doc, message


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
    proxy = f"http://127.0.0.1:{PORT}"
    for key in ("http_proxy", "https_proxy", "all_proxy"):
        env[key] = env[key.upper()] = proxy
    bypass = ["localhost", "127.0.0.1", "::1"]
    env["NO_PROXY"] = env["no_proxy"] = ",".join(bypass)
    subprocess.Popen([executable, "--proxy-server=" + proxy], env=env, start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def deactivate():
    systemctl("disable", "--now")
    (directory() / "source.json").unlink(missing_ok=True)


class Inventory(control.RouteInventory):
    pass


def discover(preset):
    doc = load()
    selector = GROUPS[preset]
    try:
        group = control._get(sock_path(), "/proxies/" + selector)
    except control.ControlError:
        # A previously installed core can still be running a one-group config.
        # Discovery is serialized with scans and config changes by route_tool.
        runtime = control._get(sock_path(), "/proxies")["proxies"]
        if GROUP not in runtime or selector in runtime:
            raise
        apply_pool(doc, doc)
        group = control._get(sock_path(), "/proxies/" + selector)
    nodes = {n["name"]:n for n in doc["nodes"]}
    if set(group["all"]) != set(nodes):
        raise control.ControlError("独立代理正在更新，请稍后复测。")
    inventory = Inventory(selector, group["now"], nodes, {}, control._uplink({}), "subscription-" + doc["id"],
                     str(sock_path()), preset, (), directory(), ())
    inventory.owners = doc["owners"]
    inventory.source_labels = {s["id"]:s["label"] for s in doc["sources"]}
    return inventory


def current(inventory):
    doc = load()
    if not doc or inventory.profile_id != "subscription-" + doc["id"]:
        raise control.ControlError("订阅来源已变化。")
    return control._group_state(inventory)["now"]


def switch(inventory, target):
    if current(inventory) != inventory.current or target not in inventory.nodes:
        raise control.ControlError("独立代理选点已变化，请重新检测。")
    api_put("/proxies/" + inventory.group, {"name":target})
    if current(inventory) != target:
        raise control.ControlError("独立代理未确认切换。")


if __name__ == "__main__":
    serve()
