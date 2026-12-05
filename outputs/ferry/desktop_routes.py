"""Offline mainland and LAN routing for the two independent proxy engines."""
import platform_ops

RULE_DIR = platform_ops.resource_dir() / "rules"
LOCAL_DOMAINS = ("localhost", "local", "lan", "home.arpa")
LOCAL_NETS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
              "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
DEFAULT_FOLLOW = "gemini"


def selector(nodes):
    names = {node["name"] for node in nodes}
    tag = "AI-ROUTE-WEB"
    while tag in names:
        tag += "-"
    return tag


def mihomo(cfg, nodes, groups, follow):
    tag = selector(nodes)
    preferred = groups[follow]
    cfg["proxy-groups"].append({"name": tag, "type":"select",
                                "proxies":[preferred, *(g for g in groups.values() if g != preferred)]})
    cfg["rule-providers"] = {name:{"type":"file", "behavior":behavior, "format":"mrs",
                                  "path":str(RULE_DIR / (name + ".mrs"))}
                             for name,behavior in (("cn-domain","domain"),("cn-ip","ipcidr"))}
    rules = cfg["rules"]
    rules.extend(f"DOMAIN-SUFFIX,{domain},DIRECT" for domain in (*LOCAL_DOMAINS,"cn"))
    rules.extend(f"{'IP-CIDR6' if ':' in net else 'IP-CIDR'},{net},DIRECT,no-resolve" for net in LOCAL_NETS)
    rules.extend(["RULE-SET,cn-domain,DIRECT", "RULE-SET,cn-ip,DIRECT,no-resolve", "MATCH," + tag])
    return cfg


def singbox(cfg, nodes, groups, follow, iface):
    tag = selector(nodes)
    direct = {"type":"direct", "tag":"DIRECT"}
    if iface:
        direct["bind_interface"] = iface
    cfg["outbounds"].extend([direct,
                             {"type":"selector", "tag":tag, "outbounds":list(groups.values()), "default":groups[follow]}])
    route = cfg["route"]
    route["rule_set"] = [{"type":"local", "tag":name, "format":"binary", "path":str(RULE_DIR/(name+".srs"))}
                         for name in ("cn-domain","cn-ip")]
    route["rules"].extend([{"domain_suffix":[*LOCAL_DOMAINS,"cn"], "action":"route", "outbound":"DIRECT"},
                           {"ip_cidr":list(LOCAL_NETS), "action":"route", "outbound":"DIRECT"},
                           {"rule_set":["cn-domain","cn-ip"], "action":"route", "outbound":"DIRECT"}])
    route["final"] = tag
    return cfg
