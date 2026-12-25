"""Offline mainland and LAN routing for the two independent proxy engines."""
import platform_ops
import ranking

RULE_DIR = platform_ops.resource_dir() / "rules"
LOCAL_DOMAINS = ("localhost", "local", "lan", "home.arpa")
LOCAL_NETS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
              "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
DEFAULT_FOLLOW = "gemini"
WEB_LOW_COST = "low_cost"
WEB_SOURCE_PREFIX = "source:"
WEB_NODE_PREFIX = "node:"
WEB_HEALTH_URL = "https://www.gstatic.com/generate_204"


def selector(nodes):
    names = {node["name"] for node in nodes}
    tag = "AI-ROUTE-WEB"
    while tag in names:
        tag += "-"
    return tag


def _unique_tag(base, used):
    tag = base
    while tag in used:
        tag += "-"
    used.add(tag)
    return tag


def low_cost_nodes(names):
    """Pick the lowest traffic-multiplier tier from names (< 1x if present, else <= 1x, else all)."""
    ordered = list(dict.fromkeys(names))
    if not ordered:
        return []
    sub_one = [n for n in ordered if ranking.node_multiplier(n) < ranking.LOW_COST_MAX]
    if sub_one:
        sub_one.sort(key=lambda n: ranking.node_multiplier(n))
        return sub_one
    le_one = [n for n in ordered if ranking.node_multiplier(n) <= ranking.LOW_COST_MAX]
    if le_one:
        return le_one
    return ordered


def web_plan(doc, ai_names, all_names, groups, follow):
    """Build the decoupled general-traffic selector topology shared by Mihomo and sing-box."""
    all_list = list(dict.fromkeys(all_names))
    ai_list = list(dict.fromkeys(ai_names))
    valid_set = set(all_list)
    used = set(all_list) | set(groups.values()) | {"DIRECT", "REJECT"}
    tag = selector([{"name": n} for n in all_list])
    used.add(tag)

    low_nodes = low_cost_nodes(ai_list or all_list)
    low_tag = _unique_tag("AI-ROUTE-WEB-LOW", used) if low_nodes else None

    source_groups = []
    if isinstance(doc, dict) and doc.get("sources"):
        excluded = doc.get("excluded", {})
        for src in doc["sources"]:
            sid = src["id"]
            if sid in excluded and excluded[sid] != "disabled":
                continue
            aliases = src.get("aliases", {})
            sub_nodes = list(dict.fromkeys(
                aliases[n["name"]] for n in src.get("nodes", [])
                if aliases.get(n["name"]) in valid_set
            ))
            if sub_nodes:
                sub_tag = _unique_tag(f"AI-ROUTE-WEB-SRC-{sid}", used)
                source_groups.append((sid, src.get("label") or sid, sub_tag, sub_nodes))

    members = list(groups.values())
    if low_tag:
        members.append(low_tag)
    for _, _, sub_tag, _ in source_groups:
        members.append(sub_tag)
    members.extend(all_list)
    members = list(dict.fromkeys(members))

    effective = DEFAULT_FOLLOW
    target = groups[DEFAULT_FOLLOW]
    if follow in groups:
        effective = follow
        target = groups[follow]
    elif follow == WEB_LOW_COST and low_tag:
        effective = WEB_LOW_COST
        target = low_tag
    elif isinstance(follow, str) and follow.startswith(WEB_SOURCE_PREFIX):
        sid = follow[len(WEB_SOURCE_PREFIX):]
        matched = next((sub_tag for s_id, _, sub_tag, _ in source_groups if s_id == sid), None)
        if matched:
            effective = follow
            target = matched
    elif isinstance(follow, str) and follow.startswith(WEB_NODE_PREFIX):
        node_name = follow[len(WEB_NODE_PREFIX):]
        if node_name in valid_set:
            effective = follow
            target = node_name

    return {
        "tag": tag,
        "target": target,
        "effective": effective,
        "members": members,
        "low_tag": low_tag,
        "low_nodes": low_nodes,
        "source_groups": source_groups,
    }


def mihomo(cfg, nodes, groups, follow, *, doc=None, ai_names=None):
    all_names = [node["name"] for node in nodes]
    plan = web_plan(doc, all_names if ai_names is None else ai_names, all_names, groups, follow)
    if plan["low_tag"]:
        cfg["proxy-groups"].append({
            "name": plan["low_tag"],
            "type": "url-test",
            "proxies": plan["low_nodes"],
            "url": WEB_HEALTH_URL,
            "interval": 600,
            "tolerance": 150,
            "lazy": True,
        })
    for _, _, sub_tag, sub_nodes in plan["source_groups"]:
        cfg["proxy-groups"].append({
            "name": sub_tag,
            "type": "url-test",
            "proxies": sub_nodes,
            "url": WEB_HEALTH_URL,
            "interval": 600,
            "tolerance": 150,
            "lazy": True,
        })
    preferred = plan["target"]
    ordered = [preferred, *(m for m in plan["members"] if m != preferred)]
    cfg["proxy-groups"].append({"name": plan["tag"], "type": "select", "proxies": ordered})
    cfg["rule-providers"] = {name:{"type":"file", "behavior":behavior, "format":"mrs",
                                  "path":str(RULE_DIR / (name + ".mrs"))}
                             for name,behavior in (("cn-domain","domain"),("cn-ip","ipcidr"))}
    rules = cfg["rules"]
    rules.extend(f"DOMAIN-SUFFIX,{domain},DIRECT" for domain in (*LOCAL_DOMAINS,"cn"))
    rules.extend(f"{'IP-CIDR6' if ':' in net else 'IP-CIDR'},{net},DIRECT,no-resolve" for net in LOCAL_NETS)
    rules.extend(["RULE-SET,cn-domain,DIRECT", "RULE-SET,cn-ip,DIRECT,no-resolve", "MATCH," + plan["tag"]])
    return cfg


def singbox(cfg, nodes, groups, follow, iface, *, doc=None, ai_names=None, all_names=None):
    valid_all = [node["name"] for node in nodes] if all_names is None else list(all_names)
    valid_ai = valid_all if ai_names is None else list(ai_names)
    plan = web_plan(doc, valid_ai, valid_all, groups, follow)
    direct = {"type":"direct", "tag":"DIRECT"}
    if iface:
        direct["bind_interface"] = iface
    cfg["outbounds"].append(direct)
    if plan["low_tag"]:
        cfg["outbounds"].append({
            "type": "urltest",
            "tag": plan["low_tag"],
            "outbounds": plan["low_nodes"],
            "url": WEB_HEALTH_URL,
            "interval": "10m",
            "tolerance": 150,
            "idle_timeout": "30m",
        })
    for _, _, sub_tag, sub_nodes in plan["source_groups"]:
        cfg["outbounds"].append({
            "type": "urltest",
            "tag": sub_tag,
            "outbounds": sub_nodes,
            "url": WEB_HEALTH_URL,
            "interval": "10m",
            "tolerance": 150,
            "idle_timeout": "30m",
        })
    cfg["outbounds"].append({
        "type": "selector",
        "tag": plan["tag"],
        "outbounds": plan["members"],
        "default": plan["target"],
    })
    route = cfg["route"]
    route["rule_set"] = [{"type":"local", "tag":name, "format":"binary", "path":str(RULE_DIR/(name+".srs"))}
                         for name in ("cn-domain","cn-ip")]
    route["rules"].extend([{"domain_suffix":[*LOCAL_DOMAINS,"cn"], "action":"route", "outbound":"DIRECT"},
                           {"ip_cidr":list(LOCAL_NETS), "action":"route", "outbound":"DIRECT"},
                           {"rule_set":["cn-domain","cn-ip"], "action":"route", "outbound":"DIRECT"}])
    route["final"] = plan["tag"]
    return cfg
