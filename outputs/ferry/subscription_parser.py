"""Download, parse and sanitize Clash / Mihomo subscriptions safely."""
from datetime import date
import http.client
import ipaddress
import json
import os
import re
import stat
from urllib.error import HTTPError
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener, getproxies, proxy_bypass_environment, urlopen

import yaml

import control

GROUP = "AI-ROUTE"
# Keep the legacy Gemini group name so its persisted choice survives upgrades.
GROUPS = {"gemini": GROUP, "claude": "AI-ROUTE-CLAUDE", "openai": "AI-ROUTE-GPT"}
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


def _is_loopback(host):
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _fallback_opener(parsed, local_proxy=None):
    """Switch between direct and proxy transport on connection failure."""
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    proxies = getproxies()
    using_proxy = bool(proxies.get(scheme) or proxies.get("all")) and not proxy_bypass_environment(host, proxies)
    if using_proxy:
        return build_opener(ProxyHandler({}))
    if not _is_loopback(host) and local_proxy is not None:
        local = local_proxy()
        if local:
            return build_opener(ProxyHandler({"http": local, "https": local}))
    return None


def _read_response(open_fn, request):
    with open_fn(request, timeout=15) as response:
        return response.read(MAX_BYTES + 1), response.headers.get("Subscription-Userinfo", "")


def _handle_http_error(err):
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


def _make_request(url):
    return Request(url, headers={"User-Agent": "clash.meta/ferry", "Accept-Encoding": "identity"})


JMS_HOST_RE = re.compile(r"^(?:[a-z0-9-]+\.)?(?:jmssub\d*|justmysocks\d*)\.net$", re.I)
JMS_COUNTER_HOSTS = ("justmysocks.net", "justmysocks5.net", "justmysocks3.net", "justmysocks2.net")


def normalize_jms_url(url):
    """Ensure Just My Socks getsub.php URLs request Clash YAML format."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not parsed.path.rstrip("/").lower().endswith("/members/getsub.php"):
        return url
    if not JMS_HOST_RE.match(host):
        return url
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    keys = {k.lower(): v for k, v in pairs}
    service = keys.get("service", "").strip()
    ident = keys.get("id", "").strip()
    if not service.isdigit() or not ident or any(c.isspace() for c in ident):
        return url
    if keys.get("format", "").strip().lower() == "clash":
        return url
    updated = [(k, v) for k, v in pairs if k.lower() != "format"]
    updated.append(("format", "clash"))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(updated), parsed.fragment))


def jms_counter_urls(url, *, hosts=None):
    """Build Just My Socks getbwcounter.php URLs from a getsub.php subscription URL."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not parsed.path.rstrip("/").lower().endswith("/members/getsub.php"):
        return []
    if hosts is None and not JMS_HOST_RE.match(host):
        return []
    qs = parse_qs(parsed.query)
    service = (qs.get("service") or [""])[0].strip()
    ident = (qs.get("id") or [""])[0].strip()
    if not service.isdigit() or not ident or any(c.isspace() for c in ident):
        return []
    query = urlencode({"service": service, "id": ident})
    if hosts is not None:
        return [f"{parsed.scheme}://{h}/members/getbwcounter.php?{query}" for h in hosts]
    candidates = []
    if "justmysocks" in host:
        candidates.append(host)
    for fallback in JMS_COUNTER_HOSTS:
        if fallback not in candidates:
            candidates.append(fallback)
    return [f"https://{h}/members/getbwcounter.php?{query}" for h in candidates]


def parse_jms_usage(raw):
    """Parse Just My Socks getbwcounter.php JSON into Ferry's standard usage dict."""
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    info = {}
    limit_b = data.get("monthly_bw_limit_b")
    used_b = data.get("bw_counter_b")
    reset_day = data.get("bw_reset_day_of_month")
    if isinstance(limit_b, int) and not isinstance(limit_b, bool) and limit_b > 0:
        info["total"] = limit_b
    if isinstance(used_b, int) and not isinstance(used_b, bool) and used_b >= 0:
        info["upload"] = 0
        info["download"] = used_b
    if isinstance(reset_day, int) and not isinstance(reset_day, bool) and 1 <= reset_day <= 31:
        info["reset_day"] = reset_day
    return info


def fetch_jms_usage(url, *, open_fn=urlopen, local_proxy=None, hosts=None):
    """Best-effort fetch of Just My Socks monthly bandwidth counter."""
    candidates = jms_counter_urls(url, hosts=hosts)
    if not candidates:
        return {}
    primary_open = build_opener().open if open_fn is urlopen else open_fn
    for counter_url in candidates:
        parsed = urlsplit(counter_url)
        raw = None
        try:
            with primary_open(_make_request(counter_url), timeout=8) as resp:
                raw = resp.read(65536)
        except HTTPError as err:
            err.close()
            continue
        except (OSError, ValueError, http.client.HTTPException):
            opener = _fallback_opener(parsed, local_proxy=local_proxy)
            if opener is None:
                continue
            try:
                with opener.open(_make_request(counter_url), timeout=8) as resp:
                    raw = resp.read(65536)
            except (HTTPError, OSError, ValueError, http.client.HTTPException):
                continue
        if raw:
            info = parse_jms_usage(raw)
            if info:
                return info
    return {}


def download(url, *, usage=None, open_fn=urlopen, local_proxy=None):
    url = normalize_jms_url(url)
    parsed = urlsplit(url)
    if (len(url) > 8192 or parsed.scheme not in ("http", "https")
            or not parsed.hostname or any(c.isspace() for c in url)):
        raise control.ControlError("请输入完整的 HTTP 或 HTTPS 订阅链接。")
    # Avoid urllib's process-global _opener singleton caching stale proxy env vars.
    primary_open = build_opener().open if open_fn is urlopen else open_fn
    try:
        raw, userinfo = _read_response(primary_open, _make_request(url))
    except HTTPError as err:
        _handle_http_error(err)
    except (OSError, ValueError, http.client.HTTPException):
        opener = _fallback_opener(parsed, local_proxy=local_proxy)
        if opener is None:
            raise control.ControlError("订阅下载失败，请检查链接、网络或订阅有效期。") from None
        try:
            # ProxyHandler mutates Request in place, so build a fresh instance.
            raw, userinfo = _read_response(opener.open, _make_request(url))
        except HTTPError as err:
            _handle_http_error(err)
        except (OSError, ValueError, http.client.HTTPException):
            raise control.ControlError("订阅下载失败，请检查链接、网络或订阅有效期。") from None
    result = parse(raw, usage=usage, userinfo=userinfo)
    if usage is not None and not usage.get("total"):
        usage.update(fetch_jms_usage(url, open_fn=open_fn, local_proxy=local_proxy))
    return result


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
    result["ws-opts"] = {"path": path, "headers": headers, **options}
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


def safe_options(value, seen, depth=0):
    if depth > 24:
        return False
    if isinstance(value, (dict, list)):
        obj_id = id(value)
        if obj_id in seen:
            return False
        seen.add(obj_id)
        try:
            if isinstance(value, dict):
                return all(isinstance(k, str) and k.lower() not in
                           {"path-to-client-cert", "ech-opts", "ech-config", "certificate", "private-key",
                            "ca", "ca-str", "client-cert", "client-key", "plugin-path", "restls-script", "script"}
                           and safe_options(v, seen, depth + 1) for k, v in value.items())
            return all(safe_options(v, seen, depth + 1) for v in value)
        finally:
            seen.remove(obj_id)
    return type(value) in (int, bool, str, float) or value is None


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


def read_local(path, *, usage=None):
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise control.ControlError("请选择普通的 YAML 配置文件。")
            return parse(stream.read(MAX_BYTES + 1), usage=usage)
    except OSError:
        raise control.ControlError("无法读取本地配置文件，请检查文件位置和读取权限。") from None
