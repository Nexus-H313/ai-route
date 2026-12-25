#!/usr/bin/python3
"""按选定的 AI 服务检测并优选线路。"""
from collections import Counter
import math
import statistics
import subprocess
import sys
import time
import uuid

import cli
import control
import core_recovery
from core_recovery import (
    auto_core_enabled,
    automatic_recovery,
    both_rounds_ok,
    comparison_address,
    connection_activity,
    core_operation,
    live_service_ok,
    recovery_peers,
    reset_core_reports,
    test_engine,
)
import platform_ops
import power
import probe
import ranking
import storage
from storage import (
    PREFERENCE_CHOICES,
    SERVICE_CHECK_KEYS,
    STATE,
    change_time,
    claude_check_status,
    claude_checks_pending,
    digest,
    environment_file,
    get_preset,
    paused,
    preferences,
    progress,
    queued_request,
    read_environment,
    read_json,
    read_report,
    request_pending,
    row_status,
    save_json,
    scan_lock,
    scheduled_enabled,
    scoped_file,
    select_preset,
    selection,
    service_check_enabled,
    set_paused,
    set_preference,
    settings_lock,
    state_dir,
    table_order,
    valid_preference,
)
import subscription
from targets import LEGACY_ENDPOINT_SLOTS, PRESETS, is_country_supported, slot_errors, slot_values

SHORTLIST = 4
WORKERS = 4
TIMEOUT = 8
ENDPOINTS = LEGACY_ENDPOINT_SLOTS
REGION_BLOCK_DURATIONS = (3600, 6 * 3600, 24 * 3600)
REGION_STRIKE_WINDOW = 48 * 3600
HIGH_RETRANS_COOLDOWN = 20 * 60
IDLE_WINDOW_SECONDS = 30 * 60
IDLE_REVIEW_SECONDS = 20 * 60
_SERVICE_GROUP_LABELS = {"gemini": "Gemini", "claude": "Claude", "openai": "GPT/Codex"}
_PROBE_HOSTS = frozenset(host.lower() for spec in PRESETS.values() for host in spec.hosts if host)


class TargetChanged(Exception):
    """A newer selection superseded this scan."""


class ManualScanQueued(Exception):
    """A background probe yields its scan lock to a queued manual check."""


def request_claude_checks(node=None):
    with settings_lock():
        subscription.require_running()
        current = selection()
        if current[0] != "claude":
            raise ValueError("请先选择 Claude 检测目标")
        request = {"node": node, "selection": list(current), "id": uuid.uuid4().hex}
        save_json("request-claude-check", request)
    wake_requested_worker("request-claude-check", request)


def set_scheduled(enabled):
    with power.operation_lock(), settings_lock():
        previous = scheduled_enabled()
        save_json("schedule.json", {"enabled": bool(enabled)})
        if subscription.stopped() or platform_ops.IS_WINDOWS:
            return
        action = "enable" if enabled else "disable"
        try:
            subprocess.run(["systemctl", "--user", action, "--now", "ferry.timer"],
                           check=True, timeout=10, capture_output=True)
        except (OSError, subprocess.SubprocessError) as err:
            save_json("schedule.json", {"enabled": previous})
            raise RuntimeError("未能更新定时检测，请检查用户定时器。") from err


def sync_history(inventory, now, preset="gemini"):
    state = read_json(scoped_file("state", preset))
    context = digest((inventory.profile_id, inventory.group, inventory.uplink))
    if state.get("context") != context:
        state = {"context": context, "history": {}, "signatures": {}, "last_seen": inventory.current,
                 "last_switch": 0, "manual_until": 0, "last_full": 0, "last_change": None}
    # Node selection, manual holds and cooldown belong to the Clash selector.
    # Measurements and their age belong to the selected AI service.
    shared = read_json("switch-policy.json").get(context)
    if not shared and preset != "gemini":
        legacy = read_json("state.json")
        if legacy.get("context") == context:
            shared = legacy
    if shared:
        for key in ("last_seen", "last_switch", "last_change", "manual_until"):
            state[key] = shared[key]
    if getattr(inventory, "owners", None) and state["last_seen"] not in inventory.nodes:
        # An updated subscription removed the old choice. The core falls back
        # to its first member; this is not a user's manual selection.
        state.update(last_seen=inventory.current, manual_until=0, last_switch=0)
    if state["last_seen"] != inventory.current:
        state["manual_until"] = now + preferences()["manual_seconds"]
        state["last_switch"] = now
        state["last_change"] = {"ts": now, "old": state["last_seen"], "new": inventory.current, "by": "外部改选"}
    state["last_seen"] = inventory.current
    signatures = {n: digest(cfg) for n, cfg in inventory.nodes.items()}
    owners = getattr(inventory, "owners", {})
    previous_owners = state.get("owners", {})
    state["history"] = {n: rows for n, rows in state["history"].items()
                        if n in signatures and signatures[n] == state["signatures"].get(n)
                        and previous_owners.get(n, owners.get(n)) == owners.get(n)}
    if "regions" in state:
        state["regions"] = {n: entry for n, entry in state["regions"].items() if n in state["history"]}
    if isinstance(inventory, subscription.Inventory):
        # All independent selectors probe the same physical nodes. Only reuse
        # exit geography; endpoint success and latency belong to each service.
        regions = state.setdefault("regions", {})
        for other, group in subscription.GROUPS.items():
            if other == preset:
                continue
            cached = read_json(scoped_file("state", other))
            if cached.get("context") != digest((inventory.profile_id, group, inventory.uplink)):
                continue
            for name in fresh_countries(cached, now):
                previous = regions.get(name, {})
                entry = cached["regions"][name]
                if (name in signatures and signatures[name] == cached.get("signatures", {}).get(name)
                        and owners.get(name) == cached.get("owners", {}).get(name)
                        and entry["checked"] > previous.get("checked", 0)):
                    regions[name] = dict(entry, attempted=max(entry["checked"], previous.get("attempted", 0),
                                                              entry.get("attempted", 0)))
    if owners:
        state["owners"] = owners
    if signatures != state["signatures"] or (previous_owners and previous_owners != owners):
        state["last_full"] = 0
    state["signatures"] = signatures
    return state


def relay_preference(nodes, owners, current):
    if current not in nodes or not owners:
        return {}
    relay = str(nodes[current]["server"]).casefold().rstrip(".")
    return {n: (str(cfg["server"]).casefold().rstrip(".") == relay,
                owners[n] == owners[current]) for n, cfg in nodes.items()}


def fresh_countries(state, now):
    return {n: entry["country"] for n, entry in state.get("regions", {}).items()
            if entry.get("country") and 0 <= now - entry["checked"] <= 6 * 3600}


def region_blocks(state, now):
    records = read_json(scoped_file("model-region", "gemini"))
    if records.get("context") != state.get("context"):
        return set()
    return {name for name, item in records.get("routes", {}).items()
            if item["until"] > now and item["signature"] == state.get("signatures", {}).get(name)}


def _takeover_covers_antigravity():
    if platform_ops.IS_WINDOWS or not subscription.enabled():
        return False
    try:
        import desktop_client
        coverage = desktop_client.network_takeover(subscription.proxy_port())
    except Exception:
        return False
    return "Antigravity" in (coverage.get("apps") or ())


def record_region_refusal(stamp, max_age=120):
    """Attribute the actual model denial to a recently observed client connection.
    After a switch both egresses may still own live flows; never guess a winner.
    """
    now = time.time()
    if not 0 <= now - stamp <= max_age:
        return False
    history = read_json("recent-connections.json")
    matching = [row for row in history.get("rows", [])
                if row.get("host") in ("daily-cloudcode-pa.googleapis.com","cloudcode-pa.googleapis.com")
                and row.get("group") == "Gemini" and row.get("started", now) <= stamp + 1
                and abs(row.get("last", 0) - stamp) <= 8]
    routes = {row.get("route") for row in matching
              if row.get("app") == "Antigravity" and row.get("basis") == "process"}
    if not routes and matching and _takeover_covers_antigravity():
        # Under Linux root transparent handoff (ferry-ai-network), user-space ss sees
        # the nobody bridge process as basis="unknown" while the root helper certifies
        # Antigravity is registered in eBPF. Still require a single unambiguous route.
        if all(row.get("basis") == "unknown" for row in matching):
            routes = {row.get("route") for row in matching if row.get("route")}
    if len(routes) != 1:
        return False
    node = routes.pop()
    with settings_lock():
        report = read_json(scoped_file("report", "gemini"))
        entry = next((r for r in report.get("table", []) if r["name"] == node), {})
        if not report.get("context") or not entry.get("signature"):
            return False
        file = scoped_file("model-region", "gemini")
        previous = read_json(file)
        records = previous.get("routes", {}) if previous.get("context") == report["context"] else {}
        kept = {}
        for k, v in records.items():
            last_seen = v.get("last", v.get("until", 0) - REGION_BLOCK_DURATIONS[0])
            if v.get("until", 0) > now or now - last_seen <= REGION_STRIKE_WINDOW:
                kept[k] = v
        prev = kept.get(node, {})
        same_sig = prev.get("signature") == entry["signature"]
        prev_last = prev.get("last", prev.get("until", 0) - REGION_BLOCK_DURATIONS[0]) if same_sig else 0
        if same_sig and prev.get("until", 0) > now and now - prev_last < 120:
            return False
        strikes = (int(prev.get("strikes", 1)) + 1) if same_sig else 1
        duration = REGION_BLOCK_DURATIONS[min(strikes - 1, len(REGION_BLOCK_DURATIONS) - 1)]
        kept[node] = {"until": stamp + duration, "signature": entry["signature"],
                      "strikes": strikes, "last": stamp}
        save_json(file, {"context": report["context"], "routes": kept})
    return True


def unsupported_region_nodes(countries, preset):
    """Gate 1: nodes whose exit country is officially unsupported for this AI preset."""
    return {name for name, code in countries.items() if not is_country_supported(preset, code)}


def region_peers(countries, current):
    country = countries.get(current)
    return {n for n, code in countries.items() if code == country} if country else set()


def blocked_region_nodes(countries, blocked, *, min_nodes=2):
    """Avoid an entire country only after multiple nodes in that country hit region-block.
    A single dirty exit IP (e.g. SG-06 mis-geolocated while SG-01 works) should still
    fail over within the same country first to avoid unnecessary cross-country IP jumps.
    """
    counts = Counter(countries[n] for n in blocked if countries.get(n))
    denied = {code for code, total in counts.items() if total >= min_nodes}
    return {n for n, code in countries.items() if code in denied} if denied else set()


def standby_for(stats, diversity, current, same_region=(), avoid_region=(), cost_mode="balanced"):
    options = [n for n, metric in stats.items() if n != current and metric.ready and n in diversity]
    cost_aware = cost_mode in ("prefer_low", "low_only")
    return min(options, key=lambda n: (n in avoid_region,
                                       cost_aware and ranking.is_high_cost(n),
                                       ranking.node_multiplier(n) if (cost_aware and ranking.is_high_cost(n)) else 0.0,
                                       n not in same_region, diversity[n],
                                       stats[n].transport_level != "low",
                                       -stats[n].success_rate, stats[n].score,
                                       ranking.node_multiplier(n) if cost_aware else 0.0, n), default=None)


def _row_ok(row):
    pair = slot_values(row)
    return pair is not None and all(isinstance(v, (float, int)) for v in pair)


def _cooling_high_retrans(stat, reviewed_at, now):
    if reviewed_at <= 0 or now - reviewed_at >= HIGH_RETRANS_COOLDOWN:
        return False
    if stat.transport_level == "high":
        return True
    return (stat.transport_samples >= 2 and stat.retrans_ratio is not None
            and stat.retrans_ratio >= ranking.HIGH_RETRANS)


def shortlist(history, nodes, current, preset="gemini", owners=None, same_region=(), avoid_region=(), cost_mode="balanced"):
    now = max(time.time(), max((rows[-1]["ts"] for rows in history.values() if rows), default=0))
    stats = ranking.assess(history, nodes, now)
    cost_aware = cost_mode in ("prefer_low", "low_only")
    high_cost = {n for n in nodes if ranking.is_high_cost(n)} if cost_aware else set()
    last_review = {
        name: max((r["ts"] for r in history.get(name, []) if "transport" in r), default=0)
        for name in nodes if name != current
    }
    cooling_retrans = {
        name for name, reviewed_at in last_review.items()
        if _cooling_high_retrans(stats[name], reviewed_at, now)
    }

    def provisional(name):
        rows = history.get(name, [])[-4:]
        good = [r for r in rows if _row_ok(r)]
        if not good:
            return (name in avoid_region, name in cooling_retrans, name in high_cost, 2, False, 0, 0, name)
        worst = [max(slot_values(r)) for r in good]
        return (name in avoid_region, name in cooling_retrans, name in high_cost, 0 if rows[-1] in good else 1,
                stats[name].transport_level == "high",
                1 - len(good) / len(rows), statistics.median(worst), name)

    remaining = sorted((n for n in nodes if n != current), key=provisional)
    selected = [current] if current in nodes else []
    diversity = relay_preference(nodes, owners, current)
    if (preset != "gemini" and not diversity and not same_region) or len(remaining) <= SHORTLIST:
        active_pool = [n for n in remaining if n not in cooling_retrans] or remaining
        if high_cost:
            low_pool = [n for n in active_pool if n not in high_cost]
            if len(low_pool) >= SHORTLIST:
                active_pool = low_pool
        return selected + sorted(active_pool[:SHORTLIST], key=lambda n: (n in avoid_region, n in high_cost, n not in same_region))

    # Several subscription labels (and ports) can share a single relay host.
    relays = {n: str(cfg["server"]).lower().rstrip(".") for n, cfg in nodes.items()}
    seen_relays = {relays[n] for n in selected}
    promising = set()
    for name in remaining:
        rows = history.get(name, [])
        current_stats = stats[name]
        latest_pair = slot_values(rows[-1]) if rows else None
        if (latest_pair is not None and current_stats.last_ts is not None
                and now - current_stats.last_ts <= ranking.FRESH_SECONDS
                and name not in cooling_retrans
                and all(isinstance(v, (int, float)) and 0 <= v <= ranking.MAX_TAIL_SECONDS for v in latest_pair)):
            promising.add(name)

    reliable = [n for n in remaining if stats[n].ready and stats[n].transport_level == "low"]
    # Count candidates separately from the primary: the primary itself may be
    # dead when this list is built. Leave a different provider behind a winner.
    reviewed_sources = set()
    for slot in range(SHORTLIST):
        options = [n for n in remaining if n in promising] or remaining
        if cooling_retrans:
            options = [n for n in options if n not in cooling_retrans] or options
        if avoid_region:
            options = [n for n in options if n not in avoid_region] or options
        if high_cost:
            options = [n for n in options if n not in high_cost] or options
        if same_region:
            # Keep one alternative warm in case an entire region fails together.
            prefer_local = slot != SHORTLIST - 1
            options = [n for n in options if (n in same_region) == prefer_local] or options
        if slot == 0 and diversity:
            # Also warm up an independent candidate that has only a full-scan
            # sample yet. Otherwise proven same-provider nodes can starve it.
            key = lambda n: (n in cooling_retrans, n in high_cost, diversity[n], not stats[n].ready, stats[n].transport_level != "low")
            options = [min(options, key=key)]
        elif slot == 0 and reliable:
            options = [n for n in options if n in reliable] or options
        # Reserve the final slot for the least recently reviewed working route;
        # a second label on a familiar relay can still have a different exit.
        if slot == SHORTLIST - 1 or (same_region and slot == SHORTLIST - 2):
            name = min(options, key=lambda n: (last_review[n], relays[n] in seen_relays))
        elif diversity:
            name = min(options, key=lambda n: (relays[n] in seen_relays, owners[n] in reviewed_sources))
        else:
            name = min(options, key=lambda n: relays[n] in seen_relays)
        if owners:
            reviewed_sources.add(owners[name])
        selected.append(name)
        remaining.remove(name)
        seen_relays.add(relays[name])
    return selected


def measure(inventory, state, names, rounds, phase, preset, generation, *, transport=False, full_scan=False, recent=None, background=False, cancelled=None):
    if not names:
        return
    if cancelled and cancelled():
        raise probe.ScanCancelled()
    total = len(names) * rounds
    done = 0
    started = time.time()
    if recent is None:
        recent = {}
    last_update = 0

    def report():
        nonlocal last_update
        save_json("progress.json", {"phase": phase, "done": done, "total": total, "started": started, "preset": preset,
                                    "current": inventory.current, "full_scan": full_scan, "line_count": len(inventory.nodes),
                                    "recent": list(reversed(recent.values()))})
        last_update = time.monotonic()

    report()

    def record(result):
        nonlocal done
        if cancelled and cancelled():
            raise probe.ScanCancelled()
        if background and (state_dir() / "request-full").exists():
            raise ManualScanQueued()
        if generation is not None and selection() != generation:
            raise TargetChanged()
        if result.get("preset", "gemini") != preset:
            raise RuntimeError("探测结果与检测目标不符")
        pair = slot_values(result)
        if pair is None:
            raise RuntimeError("探测结果缺少入口数据")
        history = state["history"].setdefault(result["node"], [])
        ts = time.time()
        # Windows time.time() ticks at ~15.6 ms; keep consecutive rounds strictly
        # monotonic so ranking._rounds() never collapses distinct samples.
        if history and ts <= history[-1].get("ts", 0):
            ts = history[-1]["ts"] + 1e-4
        row = {"ts": ts}
        for key, metric in zip(LEGACY_ENDPOINT_SLOTS, pair):
            row[key] = metric["seconds"] if metric["ok"] else None
            if not metric["ok"]:
                row[key + "_error"] = str(metric["error"])[:100]
        if "transport" in result:
            row["transport"] = result["transport"]
        history.append(row)
        del history[:-20]
        name = result["node"]
        if "country" in result:
            entry = state.setdefault("regions", {}).setdefault(name, {})
            entry["attempted"] = row["ts"]
            if result["country"]:
                entry.update(country=result["country"], checked=row["ts"])
        recent.pop(name, None)
        recent[name] = summarize(state, [name], now=ts)[0]
        if len(recent) > 20:
            del recent[next(iter(recent))]
        done += 1
        if done == 1 or done == total or time.monotonic() - last_update >= 0.5:
            report()

    locate = set()
    peers = region_peers(fresh_countries(state, started), inventory.current)
    priority = dict.fromkeys(peers, 1)
    priority[inventory.current] = 0
    for name in names:
        entry = state.get("regions", {}).get(name, {})
        if (started - entry.get("checked", 0) >= 3600 and
                started - entry.get("attempted", 0) >= 300):
            locate.add(name)
    probe.measure({n: inventory.nodes[n] for n in names}, resolve=inventory.resolve,
                  socket_path=inventory.socket_path, interface=inventory.uplink,
                  workers=WORKERS, timeout=TIMEOUT, rounds=rounds, on_result=record,
                  transport=transport, preset=preset, engine=getattr(inventory, "engine", "mihomo"),
                  locate=locate, priority=priority, cancelled=cancelled)
    if done != total:
        raise RuntimeError("探测返回不完整，本轮不改选")


def _state_now(state, now=None):
    base = time.time() if now is None else now
    newest = max((rows[-1]["ts"] for rows in state.get("history", {}).values() if rows), default=0)
    return max(base, newest)


def summarize(state, names, now=None):
    metrics = ranking.assess(state["history"], names, _state_now(state, now))
    table = []
    for name in names:
        info = metrics.get(name)
        if info is None:
            continue
        recent = state["history"].get(name, [])
        errors = slot_errors(recent[-1]) if recent else []

        def numeric(v):
            return v if isinstance(v, (float, int)) and math.isfinite(v) else None

        primary_p90 = numeric(info.primary_p90)
        secondary_p90 = numeric(info.secondary_p90)
        table.append(dict(name=name, samples=info.samples, rate=numeric(info.success_rate),
                          primary=primary_p90, secondary=secondary_p90,
                          gemini=primary_p90, antigravity=secondary_p90,
                          score=numeric(info.score), ready=info.ready,
                          multiplier=ranking.node_multiplier(name),
                          retrans=numeric(info.retrans_ratio), transport_samples=info.transport_samples,
                          transport_level=info.transport_level,
                          error=" / ".join(e for e in errors if e)))
    table.sort(key=table_order)
    return table


def scan_target(preset, generation, force, observe, fault=False, quick=False, background=False, dial_fault=False, cancelled=None):
    if cancelled is None:
        cancel_baseline = storage.cancel_token()
        cancelled = lambda: storage.cancel_token() != cancel_baseline
    save_json("progress.json", {"phase": "读取代理线路", "done": 0, "total": 0,
                                "started": time.time(), "preset": preset, "full_scan": bool(force)})
    now = time.time()
    refresh_warning = ""
    if not (fault or quick) and subscription.enabled():
        refresh_warning = subscription.refresh_if_due()
    if cancelled():
        raise probe.ScanCancelled()
    inventory = control.discover(preset=preset)
    if not inventory.nodes:
        raise RuntimeError("策略组没有可独立检测的线路")
    state = sync_history(inventory, now, preset)
    # Editing the viewed AI cannot invalidate another private selector. The
    # outer scan lock still serializes subscription edits and manual switches.
    if isinstance(inventory, subscription.Inventory) and (background or quick or fault):
        generation = None
    names = list(inventory.nodes)
    full = not (fault or quick) and (force or now - state["last_full"] >= preferences()["full_seconds"])
    recent = {}
    background_probe = background or quick or fault
    if full:
        measure(inventory, state, names, 1, "全量检测", preset, generation, full_scan=True, recent=recent, background=background_probe, cancelled=cancelled)
        state["last_full"] = time.time()
        state["full_ok"] = sum(_row_ok(state["history"][n][-1]) for n in names)
    if cancelled():
        raise probe.ScanCancelled()
    owners = getattr(inventory, "owners", None)
    now_mid = _state_now(state)
    countries = fresh_countries(state, now_mid)
    peers = region_peers(countries, inventory.current)
    model_blocked = region_blocks(state, now_mid) if preset == "gemini" else set()
    country_blocked = unsupported_region_nodes(countries, preset)
    blocked = model_blocked | country_blocked
    avoid_region = blocked_region_nodes(countries, model_blocked) | country_blocked
    pool = {n:cfg for n,cfg in inventory.nodes.items() if n not in blocked or n == inventory.current}
    prefer_peers = set() if inventory.current in avoid_region else peers
    cost_mode = preferences()["cost_mode"]
    candidates = shortlist(state["history"], pool, inventory.current, preset, owners, prefer_peers, avoid_region,
                           cost_mode=cost_mode)
    if dial_fault and not (peers - {inventory.current}) and isinstance(inventory, subscription.Inventory):
        report = read_json(scoped_file("report", preset))
        standby = report.get("standby")
        if (report.get("context") == state["context"] and report.get("current") == inventory.current
                and standby and standby != inventory.current and standby in pool
                and time.time() - report.get("checked", 0) <= ranking.PAIR_GAP_SECONDS):
            candidates = [inventory.current, standby]
    phase = "Antigravity 连接异常，复测当前与候选线路" if fault else "复核当前与候选线路"
    if dial_fault:
        phase = "代理连接失败，复核主备线路"
    measure(inventory, state, candidates, 2, phase, preset, generation, transport=True, full_scan=full, recent=recent, background=background_probe, cancelled=cancelled)
    now = _state_now(state)
    table = summarize(state, names, now)

    def record_external(latest):
        state.update(last_seen=latest, last_switch=now, manual_until=now + preferences()["manual_seconds"],
                     last_change={"ts": now, "old": inventory.current, "new": latest, "by": "外部改选"})

    # Serialize the final node change with selecting a different target or pausing.
    with settings_lock():
        if cancelled():
            raise probe.ScanCancelled()
        if ((generation is not None and selection() != generation)
                or ((fault or quick or background) and (not scheduled_enabled() or not service_check_enabled(preset)))
                or (fault and not preferences()["fault_checks"])):
            raise TargetChanged()
        active = control.current_choice(inventory)
        if active != inventory.current:
            record_external(active)
        diversity = relay_preference(inventory.nodes, owners, active)
        countries = fresh_countries(state, now)
        peers = region_peers(countries, active)
        model_blocked = region_blocks(state, now) if preset == "gemini" else set()
        country_blocked = unsupported_region_nodes(countries, preset)
        blocked = model_blocked | country_blocked
        avoid_region = blocked_region_nodes(countries, model_blocked) | country_blocked
        for row in table:
            if row["name"] in country_blocked:
                row.update(ready=False, error="region-unsupported")
            elif row["name"] in model_blocked:
                row.update(ready=False, error="region-block")
        if blocked:
            table.sort(key=table_order)
        cost_mode = preferences()["cost_mode"]
        decision = ranking.decide(state["history"], candidates, active, now, diversity=diversity,
                                  last_switch=state["last_switch"], manual_until=state["manual_until"],
                                  same_region=() if active in avoid_region else peers, failover_only=False,
                                  blocked=blocked, avoid_region=avoid_region, cost_mode=cost_mode)
        reason = decision.reason
        switch_error = ""
        if paused() or observe:
            reason = "本轮仅检测，保留当前线路。"
        elif decision.target and decision.target != inventory.current:
            active_stats = decision.stats.get(active)
            drop_stale = active in blocked or not (active_stats and active_stats.ready)
            try:
                control.switch(inventory, decision.target)
            except control.ControlError as err:
                switch_error = f"切换未确认：{err}"
                reason = switch_error
                active = control.current_choice(inventory)
                if active != inventory.current:
                    record_external(active)
            else:
                if drop_stale and isinstance(inventory, subscription.Inventory):
                    subscription.close_stale_connections(inventory.group, decision.target)
                origin = countries.get(active, "未知")
                dest = countries.get(decision.target, "未知")
                reason += f" · 出口地区 {origin} → {dest}"
                state.update(last_seen=decision.target, last_switch=now, manual_until=0,
                             last_change={"ts": now, "old": inventory.current, "new": decision.target, "by": "自动优选", "reason": reason})
        if (owners and not paused() and not observe and not state["last_switch"]
                and decision.stats.get(active) and decision.stats[active].ready):
            # The initial full assessment can keep the initial choice. Pin a
            # healthy choice exactly as we would after a successful switch.
            state["last_switch"] = now
        if refresh_warning:
            reason += " · " + refresh_warning
        if dial_fault:
            reason = "代理连接失败触发复测 · " + reason
        elif fault:
            reason = "Antigravity 连接异常触发复测 · " + reason
        policies = read_json("switch-policy.json")
        policies[state["context"]] = {k: state[k] for k in ("last_seen", "last_change", "manual_until", "last_switch")}
        save_json("switch-policy.json", policies)
        view = {"preset": preset, "context": state["context"], "checked": now, "last_full": state["last_full"], "last_full_count": len(names),
                "group": inventory.group, "current": state["last_seen"], "manual_until": state["manual_until"],
                "checked_nodes": len(names) if full else len(candidates), "line_count": len(names),
                "full_ok": state.get("full_ok"), "skipped": dict(inventory.skipped), "warnings": list(inventory.warnings),
                "reason": reason, "last_change": state["last_change"], "table": table,
                "switch_error": switch_error, "refresh_warning": refresh_warning}
        primary = view["current"]
        view["trend"] = [sample for sample in state.get("trend", []) if now - sample["ts"] <= 3600]
        samples = state["history"].get(inventory.current, [])[-2:] if inventory.current in candidates else []
        if samples:
            pairs = [slot_values(row) for row in samples]
            value = (max(v for pair in pairs for v in pair)
                     if all(pair is not None and all(v is not None for v in pair) for pair in pairs) else None)
            view["trend"].append({"ts": now, "seconds": value, "node": inventory.current})
        state["trend"] = view["trend"]
        view["stable_primary"] = True
        if owners:
            paths = relay_preference(inventory.nodes, owners, primary)
        else:
            relay = str(inventory.nodes.get(primary, {}).get("server", "")).casefold().rstrip(".")
            paths = {name: (str(cfg.get("server", "")).casefold().rstrip(".") == relay, True)
                     for name, cfg in inventory.nodes.items()}
        peers = region_peers(countries, primary)
        view["standby"] = standby_for({n:m for n,m in decision.stats.items() if n not in blocked},
                                      paths, primary, peers, avoid_region,
                                      cost_mode=cost_mode) if primary in inventory.nodes else None
        for row in table:
            row["signature"] = state["signatures"][row["name"]]
            row["country"] = countries.get(row["name"])
            if owners:
                row["source"] = inventory.source_labels[owners[row["name"]]]
        if peers:
            table.sort(key=lambda row: (not row["ready"], row["name"] not in peers, table_order(row)))
        save_json(scoped_file("state", preset), state)
        save_json(scoped_file("report", preset), view)
        if read_json("error.json").get("preset", "gemini") == preset:
            (state_dir() / "error.json").unlink(missing_ok=True)
    print(f"{change_time(now)}  {PRESETS[preset].title}  {view['current']}  {reason}", flush=True)
    if ((quick or background or fault) and not observe and isinstance(inventory, subscription.Inventory)
            and primary == inventory.current and not decision.target and candidates):
        failed = all(len(state["history"][n]) >= 2 and all(not _row_ok(row) for row in state["history"][n][-2:])
                     for n in candidates)
        if automatic_recovery(preset, candidates, routine=not (failed or fault)):
            return
    if preset == "claude" and not quick and not background:
        extra_checks(generation, names=names if full else candidates, refresh=force)


def extra_checks(generation, *, names=None, node=None, refresh=False, detail=False):
    import claude_checks

    def guard():
        if selection() != generation:
            raise TargetChanged()

    def stage(phase, done, total):
        guard()
        save_json("progress.json", {"kind": "claude-checks", "preset": "claude", "phase": phase,
                                    "done": done, "total": total, "started": started})

    guard()
    started = time.time()
    stage("读取 Claude 环境检测线路", 0, 0)
    previous = read_environment()
    try:
        inventory = control.discover(preset="claude")
        if detail:
            name = node or inventory.current
            if name not in inventory.nodes:
                raise control.ControlError("所选节点已不在 Claude 的实际策略组中")
            names = [name]
        else:
            names = [n for n in names or [] if n in inventory.nodes]
        return claude_checks.collect(inventory, names, previous, refresh=refresh, detail=detail,
                                     publish=lambda d: save_json(environment_file(), d),
                                     stage=stage, guard=guard)
    except TargetChanged:
        raise
    except Exception as exc:
        summary = str(exc) if isinstance(exc, control.ControlError) else type(exc).__name__
        previous = read_environment()
        previous.update(issue="专项检测未完成：" + summary, updated=time.time())
        save_json(environment_file(), previous)
        print(previous["issue"], file=sys.stderr, flush=True)
        return previous


def check_one_claude(node=None):
    with scan_lock() as acquired:
        if not acquired:
            print("已有检测在运行，请稍后补测。")
            return False
        try:
            data = extra_checks(selection(), node=node, refresh=True, detail=True)
        except TargetChanged:
            print("检测目标已改变，本次专项检测已结束。")
            return False
        if not data.get("issue"):
            name = node or data.get("desktop_choice")
            route = data.get("routes", {}).get(name, {})
            page = data.get("route_pages", {}).get(name, {})
            print(name or "所选线路", route.get("summary", "尚无线路结果"))
            print("所选线路", page.get("summary", "尚无检测结果"))
            print("桌面默认网络", data.get("browser_network", {}).get("summary", "尚无检测结果"))
            print("本机浏览器", data.get("browser", {}).get("summary", "尚无检测结果"))
        return not data.get("issue")


def run_scan(force=False, observe=False, preset=None, wait=False, scheduled=False, fault_generation=None, quick_generation=None, pool_target=None, dial_fault=False):
    fault = fault_generation is not None or dial_fault
    with scan_lock(wait=wait) as acquired:
        if not acquired:
            if not dial_fault:
                print("已有检测在运行。")
            return False
        root = state_dir()
        if subscription.stopped():
            for name in ("request-full", "request-claude-check"):
                (root / name).unlink(missing_ok=True)
            return False
        single = None
        with settings_lock():
            generation = selection()
            inbox = root / "request-claude-check"
            request = root / "request-full"
            if quick_generation is not None and (quick_generation != generation or not subscription.enabled()):
                return True
            if pool_target is not None and (not subscription.enabled() or not (scheduled or fault)):
                return True
            if dial_fault and (pool_target not in PRESETS or not subscription.enabled() or not preferences()["fault_checks"]):
                return False
            if fault_generation is not None and (fault_generation != generation or not preferences()["fault_checks"]
                                                or (pool_target or generation[0]) != "gemini"):
                return True
            if (scheduled or fault) and (not scheduled_enabled() or request.exists() or inbox.exists()):
                return not dial_fault
            if wait and inbox.exists():
                incoming = queued_request("request-claude-check")
                inbox.unlink()
                if incoming.get("selection") == list(generation) and generation[0] == "claude":
                    single = incoming
            active = generation[0]
            target = pool_target or preset or active
            if target not in PRESETS:
                raise ValueError("检测目标无效")
            if (scheduled or fault) and not service_check_enabled(target):
                return not dial_fault
            if target != active and not observe and pool_target is None:
                raise ValueError("其他目标请用 --observe 单次检测，或用 target 命令切换")
            manual = force
            if not single and not scheduled and target == active and not observe and request.exists():
                valid = queued_request("request-full").get("selection") == list(generation)
                request.unlink()
                manual = manual or valid
            if not (manual or single or scheduled or fault):
                return True
        try:
            if single:
                extra_checks(generation, node=single.get("node"), refresh=True, detail=True)
            elif quick_generation is not None:
                scan_target(target, generation, False, observe, quick=True)
            elif fault:
                scan_target(target, generation, False, observe, fault=True, dial_fault=dial_fault)
            elif pool_target is not None or (scheduled and subscription.enabled()):
                scan_target(target, generation, False, observe, background=True)
            else:
                scan_target(target, generation, manual, observe)
        except probe.ScanCancelled:
            print("检测到用户操作，上一轮检测已中止。", flush=True)
        except ManualScanQueued:
            print("后台检测已让位给手动全检。", flush=True)
        except TargetChanged:
            print("已切换检测目标，上一轮检测已结束。", flush=True)
        except (control.ControlError, RuntimeError, OSError, ValueError) as err:
            if (isinstance(err, control.ControlError) and (scheduled or fault) and not observe
                    and automatic_recovery(target, (), controller_down=True)):
                return True
            message = str(err) if isinstance(err, (control.ControlError, RuntimeError)) else type(err).__name__
            save_json("error.json", {"ts": time.time(), "preset": target, "message": message[:220]})
            raise
    return True


def _row_matches_service(row, service):
    if not isinstance(row, dict):
        return False
    host = str(row.get("host") or "").strip().lower().rstrip(".")
    app = str(row.get("app") or "").strip().lower()
    # Exclude Ferry's own 5-minute live_service_ok curl probes from counting as real user activity.
    if app in ("curl", "curl.exe") and host in _PROBE_HOSTS:
        return False
    group = str(row.get("group") or "").strip()
    label = _SERVICE_GROUP_LABELS.get(service)
    if label and (group == label or group.endswith("→ " + label)):
        return True
    if host:
        domains = subscription.SERVICE_DOMAINS.get(service, ())
        if any(host == d or host.endswith("." + d) for d in domains):
            return True
    return False


def service_last_activity(service, history=None, now=None):
    """Return the latest real client connection timestamp for service, or 0 if none."""
    if history is None:
        try:
            history = read_json("recent-connections.json")
        except (OSError, ValueError):
            return 0.0
    if not isinstance(history, dict):
        return 0.0
    ts = time.time() if now is None else float(now)
    latest = 0.0
    for row in history.get("rows") or ():
        if not _row_matches_service(row, service):
            continue
        try:
            stamp = float(row.get("last") or row.get("started") or 0)
        except (TypeError, ValueError):
            stamp = 0.0
        if row.get("active"):
            stamp = max(stamp, ts)
        if stamp > latest:
            latest = stamp
    return latest


def effective_review_seconds(service, prefs, now=None, history=None):
    """Throttle background review cadence to 20m when a service had no real connections in 30m."""
    base = prefs["review_seconds"]
    if history is None:
        try:
            history = read_json("recent-connections.json")
        except (OSError, ValueError):
            return base
    if not isinstance(history, dict) or not history.get("checked"):
        return base
    ts = time.time() if now is None else float(now)
    last = service_last_activity(service, history=history, now=ts)
    if last > 0 and ts - last < IDLE_WINDOW_SECONDS:
        return base
    return max(base, IDLE_REVIEW_SECONDS)


def watch_faults(stop=None):
    from model_faults import ModelFaultTail

    tail = None
    watched = None
    pending_region = 0
    attempts = {}
    next_check = 0
    while stop is None or not stop.is_set():
        prefs = preferences()
        generation = selection() if scheduled_enabled() else None
        independent = generation is not None and subscription.enabled()
        watch_key = "independent" if independent else generation
        gemini_faults = (
            bool(generation)
            and (generation[0] == "gemini" or independent)
            and prefs["fault_checks"]
            and service_check_enabled("gemini", prefs)
        )
        if not gemini_faults:
            tail = watched = None
            pending_region = 0
        elif watch_key != watched:
            pending_region = 0
            tail = ModelFaultTail()
            watched = watch_key
            next_check = 0
        else:
            events = tail.poll()
            if "region-block" in events:
                pending_region = tail.region_time
            matched = pending_region and record_region_refusal(pending_region)
            if matched or (pending_region and time.time() - pending_region > 15):
                pending_region = 0
            if matched or (any(e != "region-block" for e in events) and time.monotonic() >= next_check):
                next_check = time.monotonic() + 120
                try:
                    run_scan(fault_generation=generation, pool_target="gemini" if independent else None)
                except (control.ControlError, RuntimeError, OSError, ValueError) as err:
                    print(f"Antigravity 快速复测未完成（{type(err).__name__}）", file=sys.stderr, flush=True)
        if independent:
            now = time.time()
            try:
                conn_history = read_json("recent-connections.json")
            except (OSError, ValueError):
                conn_history = {}
            due = []
            for service in PRESETS:
                if not service_check_enabled(service, prefs):
                    attempts.pop(service, None)
                    continue
                cadence = effective_review_seconds(service, prefs, now, conn_history)
                report = read_json(scoped_file("report", service))
                last = max(report.get("checked", 0), attempts.get(service, 0))
                if now - last >= cadence:
                    due.append((last, service != generation[0], service, report.get("last_full", 0)))
            if due:
                _, _, service, last_full = min(due)
                quick = now - last_full < prefs["full_seconds"]
                try:
                    ran = run_scan(scheduled=True, pool_target=service,
                                   quick_generation=generation if quick else None)
                    if ran:
                        attempts[service] = time.time()
                except (control.ControlError, RuntimeError, OSError, ValueError) as err:
                    attempts[service] = time.time()
                    print(f"{PRESETS[service].title} 后台复测未完成（{type(err).__name__}）", file=sys.stderr, flush=True)
        else:
            attempts.clear()
        if stop is not None:
            stop.wait(2)
        else:
            time.sleep(2)


def _desktop_proxy():
    if platform_ops.IS_WINDOWS:
        import win_proxy
        return win_proxy
    import system_proxy
    return system_proxy


def desktop_operation(action, preset=None):
    proxy = _desktop_proxy()
    if action == "guard":
        # systemd starts this after the service stops, including normal core handovers.
        if not proxy.backup():
            return ""
        time.sleep(10)
        with scan_lock(wait=True):
            if not proxy.backup():
                return ""
            try:
                subscription.desktop_ready()
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                return proxy.direct()
            proxy.claim()
        return ""
    if action == "status":
        label = "Windows" if platform_ops.IS_WINDOWS else "GNOME"
        state = proxy.status()
        summary = {"on": f"已接管 {label} 系统代理", "off": f"尚未接管 {label} 系统代理",
                   "external": "系统代理已被其他程序修改"}[state]
        if not platform_ops.IS_WINDOWS and state == "on":
            import desktop_client
            if desktop_client.network_takeover(subscription.proxy_port()):
                summary += "\nAI 新连接已启用系统级接管。"
            issues = desktop_client.audit_running_clients(subscription.proxy_port())
            if issues:
                summary += "\n" + "\n".join(f"提示：{item['summary']}" for item in issues)
        return summary
    if action == "takeover":
        if platform_ops.IS_WINDOWS:
            raise control.ControlError("系统级无重启接管适用于 Linux 桌面。")
        import desktop_client
        return desktop_client.ensure_network_takeover()
    if action == "sync-launchers":
        if platform_ops.IS_WINDOWS:
            return "Windows 版本通过系统代理生效，无需同步 Linux 桌面入口。"
        import desktop_client
        managed = desktop_client.sync()
        if managed:
            names = "、".join(desktop_client.APPS_BY_ID[i].label for i in managed if i in desktop_client.APPS_BY_ID)
            return f"已同步桌面客户端代理入口：{names}。"
        return "已检查桌面客户端代理入口。"
    if action == "restart-client":
        if platform_ops.IS_WINDOWS:
            raise control.ControlError("Windows 版本无需通过此命令重启桌面客户端。")
        if not preset:
            raise ValueError("缺少需要重启的客户端名称。")
        import desktop_client
        return desktop_client.restart_client(preset, expected_port=subscription.proxy_port())
    if action in ("on", "off"):
        power.set_running(action == "on")
        return "代理已启动。" if action == "on" else "代理已停止，已切换为直连。"
    storage.request_scan_cancel()
    with scan_lock(wait=True):
        if action == "follow":
            subscription.set_general_follow(preset)
            return f"非大陆流量已跟随 {PRESETS[preset].title} 的当前线路。"
        raise ValueError("未知系统代理操作")


def change_source(action, url=None, label=None):
    if action == "refresh":
        snapshot = subscription.load()
        prepared = subscription.prepare_refresh(snapshot, label)
        with subscription.source_lock():
            latest = subscription.load()
            if latest != snapshot:
                snapshot = latest
                prepared = subscription.prepare_refresh(snapshot, label)
            if prepared[0]["nodes"] == snapshot["nodes"]:
                _, warning = subscription.commit_refresh(snapshot, prepared)
                return warning or "订阅已更新，线路无变化。"
    storage.request_scan_cancel()
    with scan_lock(wait=True), subscription.source_lock():
        previous = subscription.load()
        warning = ""
        if action == "remove":
            doc = subscription.remove_source(label)
        elif action in ("enable", "disable"):
            doc = subscription.set_source_enabled(label, action == "enable")
        elif action == "refresh":
            # An import, removal or another refresh may have won the race.
            if previous != snapshot:
                prepared = subscription.prepare_refresh(previous, label)
            doc, warning = subscription.commit_refresh(previous, prepared)
            if doc["nodes"] == previous["nodes"]:
                return warning or "订阅已更新，线路无变化。"
        elif action == "import-file":
            doc = subscription.activate_file(url, label)
        elif action == "import-qr":
            import qr_import
            doc = subscription.activate(qr_import.image_url(url), label)
        elif action == "import-clash-list":
            doc, warning = subscription.import_clash_sources(url or [])
        elif action in ("import", "import-clash"):
            address = control.active_subscription_url() if action == "import-clash" else url
            doc = subscription.activate(address, label)
        else:
            raise ValueError("未知订阅操作")
        if doc:
            prev_auto_excluded = {sid for sid, r in previous.get("excluded", {}).items() if r != "disabled"}
            curr_auto_excluded = {sid for sid, r in doc.get("excluded", {}).items() if r != "disabled"}
            curr_manual_excluded = {sid for sid, r in doc.get("excluded", {}).items() if r == "disabled"}
            restored = [s["label"] for s in doc["sources"]
                        if s["id"] in prev_auto_excluded and s["id"] not in curr_auto_excluded
                        and s["id"] not in curr_manual_excluded]
            paused_now = [s["label"] for s in doc["sources"]
                          if s["id"] in curr_auto_excluded and s["id"] not in prev_auto_excluded]
            notes = []
            if restored:
                notes.append("已恢复纳入：" + "、".join(restored))
            if paused_now:
                notes.append("已自动暂停：" + "、".join(paused_now))
            elif curr_auto_excluded:
                notes.append(f"已自动暂停 {len(curr_auto_excluded)} 份无额度/到期订阅")
            elif doc.get("all_unavailable"):
                notes.append("所有已启用订阅均无额度或已到期，暂保留现有线路")
            if action == "disable":
                message = f"已暂停「{label}」参与选线 · 当前 {len(doc['nodes'])} 条线路"
                if notes:
                    message += " · " + "；".join(notes)
            elif action == "enable":
                src = next((s for s in doc["sources"] if s["label"] == label), None)
                if src and src["id"] in curr_auto_excluded:
                    message = f"已开启「{label}」，但该订阅当前无额度或已到期"
                else:
                    message = f"已启用「{label}」参与选线 · 当前 {len(doc['nodes'])} 条线路"
                if notes:
                    message += " · " + "；".join(notes)
            else:
                if curr_manual_excluded:
                    notes.append(f"已手动暂停 {len(curr_manual_excluded)} 份订阅")
                message = (f"{len(doc['sources'])} 份订阅 · {len(doc['nodes'])} 条线路"
                           f" · 跳过 {doc['skipped']} 项。本地代理 127.0.0.1:{subscription.proxy_port()}")
                if notes:
                    message += " · " + "；".join(notes)
                if warning:
                    message += " · " + warning
                if subscription.stopped():
                    message = f"已保存 {len(doc['sources'])} 份订阅 · {len(doc['nodes'])} 条线路。点「启动代理」后生效。"
                    if notes:
                        message += " " + "；".join(notes)
                    if warning:
                        message += " " + warning
                elif not previous:
                    proxy = _desktop_proxy()
                    try:
                        desktop_message = proxy.claim()
                    except Exception:
                        desktop_message = "订阅已保存，后台将重试接管系统代理。"
                    if desktop_message:
                        message += " · " + desktop_message
        else:
            message = "已移除独立订阅。" + control.source_prompt()
        with settings_lock():
            root = state_dir()
            if doc and (not previous or doc["id"] != previous["id"] or doc["nodes"] != previous["nodes"]):
                for name in PRESETS:
                    (root / scoped_file("report", name)).unlink(missing_ok=True)
                (root / environment_file()).unlink(missing_ok=True)
            preset = get_preset()
            save_json("target.json", {"preset": preset, "generation": uuid.uuid4().hex})
            for name in ("request-full", "request-claude-check", "error.json"):
                (root / name).unlink(missing_ok=True)
            if doc and not subscription.stopped():
                save_json("request-full", {"selection": list(selection())})
        if doc and not subscription.stopped():
            start_worker()
        return message


def select_node(target, generation, context, signature):
    # The UI runs this outside the GTK thread; interrupt any active scan promptly.
    storage.request_scan_cancel()
    with scan_lock(wait=True), settings_lock():
        subscription.require_running()
        if selection() != generation:
            raise control.ControlError("线路来源或检测目标已变化，请重新选择。")
        preset = generation[0]
        inventory = control.discover(preset=preset)
        state = sync_history(inventory, time.time(), preset)
        if context != state["context"] or not signature or state["signatures"].get(target) != signature:
            raise control.ControlError("该线路的订阅配置已变化，请重新检测。")
        if inventory.current == target:
            return
        control.switch(inventory, target)
        if isinstance(inventory, subscription.Inventory):
            subscription.close_stale_connections(inventory.group, target)
        now = time.time()
        hold = now + preferences()["manual_seconds"]
        change = {"ts": now, "old": inventory.current, "new": target, "by": "手动选择"}
        policy = dict(last_seen=target, last_switch=now, manual_until=hold, last_change=change)
        state.update(policy)
        shared = read_json("switch-policy.json")
        shared[context] = policy
        save_json("switch-policy.json", shared)
        save_json(scoped_file("state", preset), state)
        report = read_report(preset)
        if report.get("context") == context:
            report.update(current=target, manual_until=hold, last_change=change, standby=None, switch_error="",
                          reason=f"已手动选择线路，保护 {int((hold - now) / 60)} 分钟")
            save_json(scoped_file("report", preset), report)


def start_worker():
    if platform_ops.IS_WINDOWS:
        import win_supervisor
        win_supervisor.get_supervisor().wake_worker()
        return
    subprocess.run(["systemctl", "--user", "start", "--no-block", "ferry.service"], check=True, timeout=10)


def request_full(preset=None):
    with settings_lock():
        subscription.require_running()
        active = selection()
        if preset is not None and preset != active[0]:
            raise RuntimeError("检测目标已变化，请重新开始检测。")
        request = {"selection": list(active), "id": uuid.uuid4().hex}
        save_json("request-full", request)
    wake_requested_worker("request-full", request)


def wake_requested_worker(marker, request):
    try:
        start_worker()
    except (OSError, subprocess.SubprocessError):
        # The path unit can already have picked up the request. Remove only
        # our own unconsumed marker so a failed submission can be retried.
        with settings_lock():
            if queued_request(marker) == request:
                (state_dir() / marker).unlink()
                raise


status = cli.status


def main():
    return cli.main(sys.modules[__name__])


if __name__ == "__main__":
    sys.exit(main())
