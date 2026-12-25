"""Translate the supported subset of Clash nodes to sing-box without dropping transport options."""
import http.client
import json
import os
import secrets
import socket

import desktop_routes
from control import ControlError


class Unsupported(ValueError):
    pass


def fields(data, allowed):
    if not isinstance(data, dict) or data.keys() - set(allowed.split()):
        raise Unsupported("含有尚未适配的参数")


def outbound(node, iface):
    kind = node["type"]
    options = {
        "http": "username password", "socks5": "username password",
        "ss": "cipher password", "trojan": "password network ws-opts grpc-opts",
        "vmess": "uuid alterId cipher network ws-opts grpc-opts packet-encoding",
        "vless": "uuid flow encryption alterId cipher network ws-opts grpc-opts packet-encoding",
        "hysteria2": "password obfs obfs-password",
    }
    if kind not in options:
        raise Unsupported("尚未适配的协议 " + kind)
    tls = node.get("tls", False) or kind in ("trojan", "hysteria2")
    allowed = "name type server port udp tfo " + options[kind]
    if kind in ("http", "socks5", "vless", "vmess", "trojan", "hysteria2"):
        allowed += " tls"
    if tls:
        allowed += " sni servername alpn skip-cert-verify client-fingerprint reality-opts"
    fields(node, allowed)
    b = {"type": {"socks5":"socks", "ss":"shadowsocks"}.get(kind, kind), "tag":node["name"],
         "server":node["server"], "server_port":node["port"]}
    if iface:
        b["bind_interface"] = iface
    for src, dest in (("username","username"), ("password","password"), ("uuid","uuid"),
                      ("flow","flow"), ("tfo","tcp_fast_open"),
                      ("packet-encoding","packet_encoding")):
        if src in node:
            b[dest] = node[src]
    if kind == "vmess" and "alterId" in node:
        b["alter_id"] = node["alterId"]
    if kind == "vless":
        if node.get("alterId") not in (None, 0, "0"):
            raise Unsupported("VLESS 不支持非零 alterId")
        if node.get("cipher") not in (None, "", "auto", "none"):
            raise Unsupported("未适配该 VLESS 加密方式")
    if kind == "socks5":
        b["version"] = "5"
    if tls:
        if kind == "socks5":
            raise Unsupported("SOCKS over TLS 尚未适配")
        b["tls"] = {"enabled":True, "server_name":node.get("servername") or node.get("sni") or node["server"],
                    "insecure":node.get("skip-cert-verify", False)}
        if node.get("alpn"):
            b["tls"]["alpn"] = node["alpn"]
        if node.get("client-fingerprint"):
            b["tls"]["utls"] = {"enabled":True, "fingerprint":node["client-fingerprint"]}
        if "reality-opts" in node:
            reality = node["reality-opts"]
            fields(reality, "public-key short-id")
            if not reality.get("public-key"):
                raise Unsupported("缺少 Reality 公钥")
            b["tls"]["reality"] = {"enabled":True, "public_key":reality["public-key"],
                                   "short_id":reality.get("short-id","")}
    if kind in ("ss","vmess"):
        b["method" if kind == "ss" else "security"] = node.get("cipher", "auto")
    if kind == "hysteria2" and ("obfs" in node or "obfs-password" in node):
        b["obfs"] = {"type":node.get("obfs",""), "password":node.get("obfs-password","")}
    if node.get("encryption") not in (None, "", "none"):
        raise Unsupported("未适配该 VLESS 加密方式")
    network = node.get("network", "tcp")
    if network == "ws":
        ws = node.get("ws-opts", {})
        fields(ws, "path headers")
        b["transport"] = {"type":"ws", **ws}
    elif network == "grpc":
        grpc = node.get("grpc-opts", {})
        fields(grpc, "grpc-service-name")
        b["transport"] = {"type":"grpc", "service_name":grpc.get("grpc-service-name","")}
    elif network != "tcp":
        raise Unsupported("尚未适配的传输方式")
    if (("ws-opts" in node and network != "ws") or ("grpc-opts" in node and network != "grpc")):
        raise Unsupported("传输参数与节点类型不匹配")
    if node.get("udp") is False and kind not in ("http",):
        b["network"] = "tcp"
    return b


def convert(nodes, iface):
    supported, skipped = [], {}
    for node in nodes:
        try:
            supported.append(outbound(node, iface))
        except Unsupported as err:
            skipped[node["name"]] = str(err)
    return supported, skipped


def base(outbounds, inbounds, rules, final, resolver):
    return {"log":{"level":"warn", "output":os.devnull}, "dns":{"servers":[dict(resolver, tag="resolver")]},
            "inbounds":inbounds, "outbounds":outbounds,
            "route":{"default_domain_resolver":"resolver", "rules":rules, "final":final}}


def private_controller():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return {"port":sock.getsockname()[1], "secret":secrets.token_hex(32)}


def request(controller, method, path, body=None):
    client = http.client.HTTPConnection("127.0.0.1", controller["port"], timeout=3)
    try:
        client.request(method, path, json.dumps(body) if body is not None else None,
                       {"Authorization":"Bearer " + controller["secret"], "Content-Type":"application/json"})
        response = client.getresponse()
        if response.status not in (200, 204):
            raise ControlError(f"sing-box 控制器返回 HTTP {response.status}。")
        data = response.read()
        return json.loads(data) if data else None
    except (OSError, ValueError, http.client.HTTPException):
        raise ControlError("无法连接独立的 sing-box 控制器。") from None
    finally:
        client.close()


def service(nodes, iface, port, groups, domains, engine, directory, dns_servers,
            follow=desktop_routes.DEFAULT_FOLLOW, doc=None):
    outbounds, _ = convert(nodes, iface)
    names = [b["tag"] for b in outbounds]
    if not names:
        raise ControlError("这份订阅没有当前版本支持的 sing-box 节点。")
    all_names = list(names)
    extra_nodes = doc.get("extra_web_nodes", []) if isinstance(doc, dict) else []
    if extra_nodes:
        extra_outbounds, _ = convert(extra_nodes, iface)
        seen = set(all_names)
        for item in extra_outbounds:
            if item["tag"] not in seen:
                outbounds.append(item)
                all_names.append(item["tag"])
                seen.add(item["tag"])
    for group in groups.values():
        default = engine.get("choices", {}).get(group)
        outbounds.append({"type":"selector", "tag":group, "outbounds":names,
                          "default":default if default in names else names[0]})
    inbound = {"type":"mixed", "listen":"127.0.0.1", "listen_port":port}
    rules = [{"domain_suffix":list(suffixes), "action":"route", "outbound":groups[key]}
             for key, suffixes in domains.items()]
    if dns_servers:
        resolver = {"type":"udp", "server":dns_servers[0]}
        if iface:
            resolver["bind_interface"] = iface
    else:
        resolver = {"type":"local"}
    config = base(outbounds, [inbound], rules, groups["gemini"], resolver)
    config["experimental"] = {
        "clash_api":{"external_controller":f"127.0.0.1:{engine['port']}", "secret":engine["secret"]},
        "cache_file":{"enabled":True, "path":str(directory / "sing-cache.db")}}
    return desktop_routes.singbox(config, nodes + extra_nodes, groups, follow, iface,
                                  doc=doc, ai_names=names, all_names=all_names)


def probes(nodes, addresses, ports, token, iface):
    outbounds, inbounds, rules = [], [], []
    for i, (key, node) in enumerate(nodes.items()):
        tag = f"route-{i}"
        outbound_cfg = outbound(dict(node, name=tag), iface)
        outbounds.append(outbound_cfg)
        inbound = f"test-{i}"
        inbounds.append({"type":"http","tag":inbound, "listen":"127.0.0.1", "listen_port":ports[key],
                         "users":[{"username":"probe","password":token}]})
        rules.append({"inbound":inbound, "action":"route", "outbound":tag})
    hosts = {host:addr for host,addr in addresses.items() if host != addr}
    return base(outbounds, inbounds, rules, outbounds[0]["tag"], {"type":"hosts","predefined":hosts})
