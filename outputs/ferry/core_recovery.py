"""Dual-core comparison, manual handover and automatic core recovery."""
import concurrent.futures
import subprocess
import sys
import time

import control
import platform_ops
import probe
import storage
import subscription
from targets import PRESETS, slot_values

TIMEOUT = 8


def _hook(name, default):
    rt = sys.modules.get("route_tool")
    return getattr(rt, name, default) if rt is not None else default


def _fresh_countries(state, now):
    return {n: entry["country"] for n, entry in state.get("regions", {}).items()
            if entry.get("country") and 0 <= now - entry["checked"] <= 6 * 3600}


def _region_peers(countries, current):
    country = countries.get(current)
    return {n for n, code in countries.items() if code == country} if country else set()


def comparison_address(node, iface):
    try:
        return probe._address(node["server"], lambda h: subscription.resolve_relay(h, iface))
    except (OSError, ValueError):
        return None


def test_engine(engine, node, iface, address, preset):
    try:
        if engine == "sing-box":
            subscription.singbox.outbound(node, iface)
        if address is None:
            return [], "节点域名解析失败（relay-dns）"
        rows = probe.measure({node["name"]: node}, resolve=lambda _: address, interface=iface,
                             rounds=2, preset=preset, engine=engine)
        return rows, ""
    except subscription.singbox.Unsupported as err:
        return [], "节点不兼容：" + str(err)
    except (RuntimeError, OSError, ValueError):
        return [], "探测内核未就绪"


def both_rounds_ok(rows):
    if len(rows) != 2:
        return False
    for row in rows:
        pair = slot_values(row)
        if pair is None or not all(m["ok"] for m in pair):
            return False
    return True


def live_service_ok(preset):
    # Exercise the same mixed port and domain rules the application actually uses.
    return all(probe._request(platform_ops.curl_bin(), subscription.proxy_port(), None, endpoint, TIMEOUT)["ok"]
               for endpoint in PRESETS[preset].endpoints)


def connection_activity():
    try:
        rows = subscription.api_get("/connections").get("connections") or []
    except control.ControlError:
        return {}
    return {row["id"]: (row.get("upload", 0), row.get("download", 0)) for row in rows if row.get("id")}


def reset_core_reports():
    storage.save_json("core-compare.json", {})
    root = storage.state_dir()
    for key in PRESETS:
        (root / storage.scoped_file("report", key)).unlink(missing_ok=True)
    (root / storage.environment_file()).unlink(missing_ok=True)
    storage.save_json("request-full", {"selection": list(storage.selection())})


def auto_core_enabled():
    return (subscription.enabled() and not subscription.stopped()
            and storage.scheduled_enabled() and not storage.paused()
            and storage.preferences()["auto_core"])


def recovery_peers(doc, preset, current, now):
    state = storage.read_json(storage.scoped_file("state", preset))
    countries = _fresh_countries(state, now)
    # A provider can update a route while keeping its display name.
    valid = {node["name"]: countries[node["name"]] for node in doc["nodes"]
             if node["name"] in countries and state.get("signatures", {}).get(node["name"]) == storage.digest(node)}
    return _region_peers(valid, current)


def automatic_recovery(preset, candidates, controller_down=False, routine=False):
    """Called only by a background scan that owns the scan lock."""
    if not auto_core_enabled() or not storage.service_check_enabled(preset):
        return False
    live_ok = _hook("live_service_ok", live_service_ok)
    run_engine = _hook("test_engine", test_engine)
    activity = _hook("connection_activity", connection_activity)
    wake_worker = _hook("start_worker", None)

    doc = subscription.load()
    old = subscription.engine_state()["name"]
    other = "sing-box" if old == "mihomo" else "mihomo"
    previous = storage.read_json("core-recovery.json")
    now = time.time()
    event = dict(previous) if previous.get("subscription") == doc["id"] else {"subscription": doc["id"]}
    checks = event.setdefault("checks", {})
    failed_at = event.setdefault("failed_checks", {})
    if (now < event.get("retry_after", 0) or now - failed_at.get(preset, 0) < 90
            or (routine and now - checks.get(preset, 0) < 300)):
        return False
    reports = {key: storage.read_report(key) for key in PRESETS}
    try:
        choices = subscription.group_choices()
    except control.ControlError:
        if not controller_down:
            return False
        choices = {g: reports[k].get("current") for k, g in subscription.GROUPS.items()}
    else:
        if controller_down:
            return False
    group = subscription.GROUPS[preset]
    eligible, skipped = subscription.eligible_nodes(doc, other)
    primary = choices.get(group)
    ordered = dict.fromkeys([primary, reports[preset].get("standby"), *candidates, *eligible])
    compatible = [name for name in ordered if name in eligible]
    if not compatible:
        return False
    checks[preset] = now
    storage.save_json("core-recovery.json", event)
    before = activity()
    if live_ok(preset):
        return False
    failed_at[preset] = now
    # Keep the preferred route in each review and rotate through the remaining
    # compatible nodes on retries so a dead first provider cannot starve others.
    shortlist = [primary] if primary in eligible else []
    others = [name for name in compatible if name != primary]
    peers = recovery_peers(doc, preset, primary, now)
    cursors = event.setdefault("cursor", {})
    local = [n for n in others if n in peers]
    fallback = [n for n in others if n not in peers]
    local_limit = 2 if fallback else 3
    for key, pool, limit in ((preset + "-local", local, local_limit), (preset, fallback, 3)):
        if not pool:
            continue
        offset = cursors.get(key, 0) % len(pool)
        batch = (pool[offset:] + pool[:offset])[:limit - len(shortlist)]
        shortlist.extend(batch)
        cursors[key] = offset + len(batch)
    storage.save_json("core-recovery.json", event)
    iface = control._uplink({})
    for name in shortlist:
        node = eligible[name]
        address = comparison_address(node, iface)
        rows, _ = run_engine(other, node, iface, address, preset)
        if both_rounds_ok(rows):
            break
    else:
        return False
    # Preserve compatible selectors. An incompatible selector can move only to
    # a node verified independently against that service's own endpoints.
    replacements = {}
    for key, selector in subscription.GROUPS.items():
        if key != preset and choices.get(selector) in skipped:
            peers = recovery_peers(doc, key, choices[selector], now)
            ranked = [name, reports[key].get("standby"), *(r["name"] for r in reports[key].get("table", [])), *eligible]
            local = dict.fromkeys(n for n in ranked if n in peers and n in eligible)
            options = list(local)[:2]
            if name not in options:
                options.append(name)
            for option in options:
                config = eligible[option]
                relay = address if option == name else comparison_address(config, iface)
                rows, _ = run_engine(other, config, iface, relay, key)
                if both_rounds_ok(rows):
                    replacements[selector] = option
                    break
            else:
                return False
    if live_ok(preset):
        return False
    with storage.settings_lock():
        if not auto_core_enabled() or subscription.engine_state()["name"] != old:
            return False
        try:
            current = subscription.group_choices()
        except control.ControlError:
            if not controller_down:
                return False
        else:
            if current != choices or controller_down:
                return False
        after = activity()
        if any(before.get(key) != counters for key, counters in after.items()):
            return False
        # Persist a cooldown even if a restart or its verification fails.
        event["retry_after"] = time.time() + 300
        storage.save_json("core-recovery.json", event)
        try:
            subscription.change_engine(doc, other, choices, (group, name), replacements=replacements,
                                       verify=lambda: live_ok(preset) and all(
                                           live_ok(k) for k, g in subscription.GROUPS.items() if g in replacements))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
            event.update(last=time.time(), reason=str(err) if isinstance(err, RuntimeError) else "内核接管失败")
            storage.save_json("core-recovery.json", event)
            raise
        event.update(last=time.time(), reason=f"{PRESETS[preset].title} 实际代理连续失败，已从 {old} 自动切换至 {other} · {name}")
        storage.save_json("core-recovery.json", event)
        reset_core_reports()
    if wake_worker is not None:
        try:
            wake_worker()
        except (OSError, subprocess.SubprocessError):
            print("已完成内核接管，等待后台任务更新排名。", file=sys.stderr, flush=True)
    return True


def core_operation(action, preset, target=None):
    """Compare identical nodes/endpoints, then allow an explicit, freshly verified handover."""
    run_engine = _hook("test_engine", test_engine)
    wake_worker = _hook("start_worker", None)
    storage.request_scan_cancel()
    with storage.scan_lock(wait=True):
        subscription.require_running()
        doc = subscription.load()
        if not doc:
            raise control.ControlError("请先在独立模式添加订阅。")
        active = subscription.engine_state()["name"]
        other = "sing-box" if active == "mihomo" else "mihomo"
        try:
            choices = subscription.group_choices()
        except control.ControlError:
            # A stalled controller must not prevent isolated tests or recovery.
            choices = {group: storage.read_report(key).get("current") for key, group in subscription.GROUPS.items()}
        group = subscription.GROUPS[preset]
        nodes = {n["name"]: n for n in doc["nodes"]}
        _, skipped = subscription.eligible_nodes(doc, other)
        node = target or choices.get(group) or next(iter(nodes))
        if node not in nodes:
            raise control.ControlError("所选节点已从订阅移除。")
        identity = dict(active=active, other=other, preset=preset, node=node,
                        subscription=doc["id"], signature=storage.digest(doc["nodes"]), choices=choices)
        if action == "compare":
            storage.save_json("core-compare.json", {})
            iface = control._uplink({})
            lines = [f"{PRESETS[preset].title} · {node}"]
            passed = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                address = comparison_address(nodes[node], iface)
                futures = {e: pool.submit(run_engine, e, nodes[node], iface, address, preset) for e in (active, other)}
                for engine, future in futures.items():
                    rows, error = future.result()
                    passed[engine] = both_rounds_ok(rows)
                    detail = []
                    for idx, label in enumerate(PRESETS[preset].labels):
                        metrics = [pair[idx] for row in rows if (pair := slot_values(row)) is not None]
                        if metrics:
                            detail.append(label + " " + " / ".join(
                                f"{m['seconds']:.2f}s" if m["ok"] else m["error"] for m in metrics))
                    lines.append(engine + " · " + (error or "，".join(detail)))
            if skipped:
                affected = [PRESETS[key].title for key, g in subscription.GROUPS.items() if choices.get(g) in skipped]
                if affected:
                    lines.append("这些服务的当前节点不兼容，接管时将改选可用节点：" + "、".join(affected))
                lines.append(f"{other} 将跳过 {len(skipped)} 条不兼容线路：" + "、".join(skipped))
            storage.save_json("core-compare.json", dict(identity, checked=time.time(), passed=passed[other]))
            return "\n".join(lines)
        if action not in ("use", "restore"):
            raise ValueError("未知内核操作")
        if action == "restore" and active != "sing-box":
            raise control.ControlError("当前已使用 Mihomo。")
        if action == "use":
            record = storage.read_json("core-compare.json")
            if (not record.get("passed") or not 0 <= time.time() - record.get("checked", 0) <= 600
                    or any(record.get(k) != v for k, v in identity.items())):
                raise control.ControlError("请先对当前目标和节点复测，备用内核须连续两轮通过。")
        subscription.change_engine(doc, other, choices, (group, node) if action == "use" else None)
        with storage.settings_lock():
            reset_core_reports()
            storage.save_json("core-recovery.json", {"subscription": doc["id"],
                                                     "retry_after": time.time() + storage.preferences()["manual_seconds"],
                                                     "last": time.time(), "reason": f"已手动切换至 {other}。"})
        message = f"已切换至 {other} · 127.0.0.1:{subscription.proxy_port()}"
        if wake_worker is not None:
            try:
                wake_worker()
            except (OSError, subprocess.SubprocessError):
                message += "。后台复测未启动，可在服务页面手动检测。"
        return message
