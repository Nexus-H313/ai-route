#!/usr/bin/python3
"""按选定的 AI 服务检测并优选线路。"""
import argparse
import contextlib
import concurrent.futures
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import uuid

import control
import probe
import ranking
import subscription
from targets import PRESETS

STATE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "gemini-route"
SHORTLIST = 4
WORKERS = 4
TIMEOUT = 8
ENDPOINTS = ("gemini", "antigravity")


def read_json(name):
    try:
        return json.loads((STATE / name).read_text())
    except FileNotFoundError:
        return {}


def save_json(name, data):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=STATE, delete=False) as f:
        try:
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            Path(f.name).unlink(missing_ok=True)
            raise
    os.replace(f.name, STATE / name)


@contextlib.contextmanager
def settings_lock(wait=True):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / "settings.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def selection():
    prefs = read_json("target.json")
    name = prefs.get("preset","gemini")
    if name not in PRESETS:
        raise ValueError("检测目标无效")
    return name, prefs.get("generation","initial")


def get_preset():
    return selection()[0]


def scoped_file(kind, preset):
    if preset not in PRESETS:
        raise ValueError("检测目标无效")
    if subscription.enabled():
        kind = "imported-" + kind
    return f"{kind}.json" if preset == "gemini" else f"{kind}-{preset}.json"


def read_report(preset):
    report = read_json(scoped_file("report",preset))
    table = report.get("table", [])
    # Older reports counted two fast authentication responses as eligible
    # even when the paired TCP observations showed sustained retransmission.
    if any(row.get("ready") and row.get("transport_level") == "high" for row in table):
        for row in table:
            if row.get("transport_level") == "high":
                row["ready"] = False
        table.sort(key=table_order)
    if preset == "claude":
        checks = read_environment()
        if checks and (not report.get("context") or report["context"] == checks.get("context")):
            report.update(preset=preset,claude_checks=checks)
        elif checks.get("issue"):
            report.update(preset=preset,claude_checks={k:checks[k] for k in ("issue","updated") if k in checks})
    return report


def environment_file():
    return "imported-claude-environment.json" if subscription.enabled() else "claude-environment.json"


def read_environment():
    from claude_checks import upgrade_cached_labels
    return upgrade_cached_labels(read_json(environment_file()))


def request_claude_checks(node=None):
    with settings_lock():
        current = selection()
        if current[0] != "claude":
            raise ValueError("请先选择 Claude 检测目标")
        save_json("request-claude-check",{"node":node,"selection":list(current)})
    start_worker()


def claude_checks_pending():
    return (STATE/"request-claude-check").exists() or progress().get("kind") == "claude-checks"


def queued_request(name):
    try:
        data = read_json(name)
    except (UnicodeDecodeError, json.JSONDecodeError):
        # Earlier versions used an empty file for automatic checks on target changes.
        return {}
    return data if isinstance(data, dict) else {}


def request_pending(preset):
    active = selection()
    return preset == active[0] and queued_request("request-full").get("selection") == list(active)


def select_preset(preset, *, wait=True):
    if preset not in PRESETS:
        raise ValueError("检测目标无效")
    with settings_lock(wait=wait):
        if get_preset() == preset:
            return
        save_json("target.json",{"preset":preset,"generation":uuid.uuid4().hex})
        for name in ("request-full", "request-claude-check"):
            (STATE / name).unlink(missing_ok=True)


# The first entry is also the default for installations without this file.
PREFERENCE_CHOICES = {
    "fault_checks": (True, False),
    "auto_core": (True, False),
    "review_seconds": (60, 120, 300),
    "full_seconds": (3600, 1800, 7200),
    "manual_seconds": (3600, 1800, 900),
    "theme": ("system", "light", "dark"),
}


def valid_preference(key, value):
    choices = PREFERENCE_CHOICES.get(key)
    return bool(choices and type(value) is type(choices[0]) and value in choices)


def preferences():
    saved = read_json("preferences.json")
    return {key: saved[key] if isinstance(saved, dict) and valid_preference(key, saved.get(key))
            else choices[0] for key, choices in PREFERENCE_CHOICES.items()}


def set_preference(key, value):
    if not valid_preference(key, value):
        raise ValueError("设置值无效。")
    with settings_lock():
        prefs = preferences()
        prefs[key] = value
        save_json("preferences.json", prefs)


def scheduled_enabled():
    saved = read_json("schedule.json")
    return saved["enabled"] is True if "enabled" in saved else subscription.enabled()


def set_scheduled(enabled):
    with settings_lock():
        previous = scheduled_enabled()
        save_json("schedule.json", {"enabled":bool(enabled)})
        action = "enable" if enabled else "disable"
        try:
            subprocess.run(["systemctl", "--user", action, "--now", "gemini-route.timer"],
                           check=True, timeout=10, capture_output=True)
        except (OSError, subprocess.SubprocessError) as err:
            save_json("schedule.json", {"enabled":previous})
            raise RuntimeError("未能更新定时检测，请检查用户定时器。") from err


class TargetChanged(Exception):
    """A newer selection superseded this scan."""


class ManualScanQueued(Exception):
    """A background probe yields its scan lock to a queued manual check."""


def paused():
    return (STATE / "paused").exists()


def set_paused(value):
    with settings_lock():
        if value:
            (STATE / "paused").touch(mode=0o600)
        else:
            (STATE / "paused").unlink(missing_ok=True)


@contextlib.contextmanager
def scan_lock(wait=False):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / "scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            (STATE / "progress.json").unlink(missing_ok=True)


def progress():
    """A killed worker releases its lock, so stale progress is never shown."""
    if not (STATE / "scan.lock").exists():
        return {}
    with (STATE / "scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return read_json("progress.json")
    return {}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def sync_history(inventory, now, preset="gemini"):
    state = read_json(scoped_file("state",preset))
    context = digest((inventory.profile_id, inventory.group, inventory.uplink))
    if state.get("context") != context:
        state = {"context":context, "history":{}, "signatures":{}, "last_seen":inventory.current,
                 "last_switch":0, "manual_until":0, "last_full":0, "last_change":None}
    # Node selection, manual holds and cooldown belong to the Clash selector.
    # Measurements and their age belong to the selected AI service.
    shared = read_json("switch-policy.json").get(context)
    if not shared and preset != "gemini":
        legacy = read_json("state.json")
        if legacy.get("context") == context:
            shared = legacy
    if shared:
        for key in ("last_seen","last_switch","last_change","manual_until"):
            state[key] = shared[key]
    if (getattr(inventory, "owners", None) and state["last_seen"] not in inventory.nodes):
        # An updated subscription removed the old choice. The core falls back
        # to its first member; this is not a user's manual selection.
        state.update(last_seen=inventory.current, manual_until=0, last_switch=0)
    if state["last_seen"] != inventory.current:
        state["manual_until"] = now + preferences()["manual_seconds"]
        state["last_switch"] = now
        state["last_change"] = {"ts":now, "old":state["last_seen"], "new":inventory.current, "by":"外部改选"}
    state["last_seen"] = inventory.current
    signatures = {n:digest(cfg) for n,cfg in inventory.nodes.items()}
    owners = getattr(inventory, "owners", {})
    previous_owners = state.get("owners", {})
    state["history"] = {n:rows for n,rows in state["history"].items()
                        if n in signatures and signatures[n] == state["signatures"].get(n)
                        and previous_owners.get(n, owners.get(n)) == owners.get(n)}
    if "regions" in state:
        state["regions"] = {n:entry for n, entry in state["regions"].items() if n in state["history"]}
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
    return {n:entry["country"] for n, entry in state.get("regions", {}).items()
            if entry.get("country") and 0 <= now - entry["checked"] <= 6 * 3600}


def region_peers(countries, current):
    country = countries.get(current)
    return {n for n, code in countries.items() if code == country} if country else set()


def standby_for(stats, diversity, current, same_region=()):
    options = [n for n, metric in stats.items() if n != current and metric.ready and n in diversity]
    return min(options, key=lambda n: (n not in same_region, diversity[n], stats[n].transport_level != "low",
                                       -stats[n].success_rate, stats[n].score, n), default=None)


def shortlist(history, nodes, current, preset="gemini", owners=None, same_region=()):
    now = time.time()
    stats = ranking.assess(history, nodes, now)
    def provisional(name):
        rows = history.get(name, [])[-4:]
        good = [r for r in rows if all(isinstance(r.get(k),(float,int)) for k in ENDPOINTS)]
        if not good:
            return (2, False, 0, 0, name)
        worst = [max(r[k] for k in ENDPOINTS) for r in good]
        return (0 if rows[-1] in good else 1, stats[name].transport_level=="high",
                1-len(good)/len(rows), statistics.median(worst), name)
    remaining = sorted((n for n in nodes if n != current), key=provisional)
    selected = [current] if current in nodes else []
    diversity = relay_preference(nodes, owners, current)
    if (preset != "gemini" and not diversity and not same_region) or len(remaining) <= SHORTLIST:
        return selected + sorted(remaining[:SHORTLIST], key=lambda n: n not in same_region)

    # Several subscription labels (and ports) can share a single relay host.
    relays = {n: str(cfg["server"]).lower().rstrip(".") for n, cfg in nodes.items()}
    seen_relays = {relays[n] for n in selected}
    promising = set()
    last_review = {}
    for name in remaining:
        rows = history.get(name, [])
        current_stats = stats[name]
        if (rows and current_stats.last_ts is not None and now - current_stats.last_ts <= ranking.FRESH_SECONDS
                and current_stats.transport_level != "high"
                and all(isinstance(rows[-1].get(k), (int, float)) and 0 <= rows[-1][k] <= ranking.MAX_TAIL_SECONDS
                        for k in ENDPOINTS)):
            promising.add(name)
        last_review[name] = max((r["ts"] for r in rows if "transport" in r), default=0)

    reliable = [n for n in remaining if stats[n].ready and stats[n].transport_level == "low"]
    # Count candidates separately from the primary: the primary itself may be
    # dead when this list is built. Leave a different provider behind a winner.
    reviewed_sources = set()
    for slot in range(SHORTLIST):
        options = [n for n in remaining if n in promising] or remaining
        if same_region:
            # Keep one alternative warm in case an entire region fails together.
            prefer_local = slot != SHORTLIST - 1
            options = [n for n in options if (n in same_region) == prefer_local] or options
        if slot == 0 and diversity:
            # Also warm up an independent candidate that has only a full-scan
            # sample yet. Otherwise proven same-provider nodes can starve it.
            key = lambda n: (diversity[n], not stats[n].ready, stats[n].transport_level != "low")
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


def measure(inventory, state, names, rounds, phase, preset, generation, *, transport=False, full_scan=False, recent=None, background=False):
    if not names:
        return
    total = len(names)*rounds
    done = 0
    started = time.time()
    if recent is None:
        recent = {}
    last_update = 0
    def report():
        nonlocal last_update
        save_json("progress.json", {"phase":phase,"done":done,"total":total,"started":started,"preset":preset,
                                    "current":inventory.current, "full_scan":full_scan, "line_count":len(inventory.nodes),
                                    "recent":list(reversed(recent.values()))})
        last_update = time.monotonic()
    report()
    def record(result):
        nonlocal done
        if background and (STATE / "request-full").exists():
            raise ManualScanQueued()
        if generation is not None and selection() != generation:
            raise TargetChanged()
        if result.get("preset","gemini") != preset:
            raise RuntimeError("探测结果与检测目标不符")
        row = {"ts":time.time()}
        for key in ENDPOINTS:
            metric = result[key]
            row[key] = metric["seconds"] if metric["ok"] else None
            if not metric["ok"]:
                row[key+"_error"] = str(metric["error"])[:100]
        if "transport" in result:
            row["transport"] = result["transport"]
        history = state["history"].setdefault(result["node"], [])
        history.append(row)
        del history[:-20]
        name = result["node"]
        if "country" in result:
            entry = state.setdefault("regions", {}).setdefault(name, {})
            entry["attempted"] = row["ts"]
            if result["country"]:
                entry.update(country=result["country"], checked=row["ts"])
        recent.pop(name, None)
        recent[name] = summarize(state, [name])[0]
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
    probe.measure({n:inventory.nodes[n] for n in names}, resolve=inventory.resolve,
                  socket_path=inventory.socket_path, interface=inventory.uplink,
                  workers=WORKERS, timeout=TIMEOUT, rounds=rounds, on_result=record,
                  transport=transport,preset=preset,engine=getattr(inventory, "engine", "mihomo"),
                  locate=locate, priority=priority)
    if done != total:
        raise RuntimeError("探测返回不完整，本轮不改选")


def change_time(value):
    return time.strftime("%m-%d %H:%M",time.localtime(value)) if value else "—"


def row_status(row):
    if row.get("transport_level") == "high":
        return "失败 · 高重传" if row.get("error") else "连续高重传"
    if not row["samples"]:
        return "待检测"
    if row.get("error"):
        return "近期失败"
    if row["samples"] < 3:
        return "待复测"
    if row["ready"]:
        if (row.get("transport_samples", 0) >= 2 and row.get("retrans") is not None
                and row["retrans"] >= ranking.HIGH_RETRANS):
            return "双端达标 · 重传偏高"
        return "双端达标 · 低重传" if row.get("transport_level") == "low" else "双端达标"
    return "未达条件"


def table_order(row):
    return (not row["ready"], row["score"] is None, row["score"] or 0, row["name"])


def summarize(state, names):
    metrics = ranking.assess(state["history"], names, time.time())
    table = []
    for name in names:
        info = metrics.get(name)
        if info is None:
            continue
        recent = state["history"].get(name, [])
        errors = [recent[-1].get(k+"_error","") for k in ENDPOINTS] if recent else []
        def numeric(v):
            return v if isinstance(v,(float,int)) and math.isfinite(v) else None
        table.append(dict(name=name, samples=info.samples, rate=numeric(info.success_rate),
                          gemini=numeric(info.gemini_p90), antigravity=numeric(info.antigravity_p90),
                          score=numeric(info.score), ready=info.ready,
                          retrans=numeric(info.retrans_ratio),transport_samples=info.transport_samples,
                          transport_level=info.transport_level,
                          error=" / ".join(e for e in errors if e)))
    table.sort(key=table_order)
    return table


def scan_target(preset, generation, force, observe, fault=False, quick=False, background=False, dial_fault=False):
    save_json("progress.json", {"phase":"读取代理线路","done":0,"total":0,
                                "started":time.time(),"preset":preset,"full_scan":bool(force)})
    now = time.time()
    refresh_warning = ""
    if not (fault or quick) and subscription.enabled():
        refresh_warning = subscription.refresh_if_due()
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
        measure(inventory,state,names,1,"全量检测",preset,generation,full_scan=True,recent=recent,background=background_probe)
        state["last_full"] = time.time()
        state["full_ok"] = sum(all(state["history"][n][-1][k] is not None for k in ENDPOINTS)
                               for n in names)
    owners = getattr(inventory, "owners", None)
    countries = fresh_countries(state, time.time())
    peers = region_peers(countries, inventory.current)
    candidates = shortlist(state["history"],inventory.nodes,inventory.current,preset, owners, peers)
    if dial_fault and not (peers - {inventory.current}) and isinstance(inventory, subscription.Inventory):
        report = read_json(scoped_file("report",preset))
        standby = report.get("standby")
        if (report.get("context") == state["context"] and report.get("current") == inventory.current
                and standby and standby != inventory.current and standby in inventory.nodes
                and time.time() - report.get("checked", 0) <= ranking.PAIR_GAP_SECONDS):
            candidates = [inventory.current, standby]
    phase = "Antigravity 连接异常，复测当前与候选线路" if fault else "复核当前与候选线路"
    if dial_fault:
        phase = "代理连接失败，复核主备线路"
    measure(inventory,state,candidates,2,phase,preset,generation,transport=True,full_scan=full,recent=recent,background=background_probe)
    now = time.time()
    table = summarize(state,names)

    def record_external(latest):
        state.update(last_seen=latest, last_switch=now, manual_until=now+preferences()["manual_seconds"],
                     last_change={"ts":now,"old":inventory.current,"new":latest,"by":"外部改选"})

    # Serialize the final node change with selecting a different target or pausing.
    with settings_lock():
        if ((generation is not None and selection() != generation) or ((fault or quick or background) and not scheduled_enabled())
                or (fault and not preferences()["fault_checks"])):
            raise TargetChanged()
        active = control.current_choice(inventory)
        if active != inventory.current:
            record_external(active)
        diversity = relay_preference(inventory.nodes, owners, active)
        countries = fresh_countries(state, now)
        peers = region_peers(countries, active)
        decision = ranking.decide(state["history"],candidates,active,now, diversity=diversity,
                                  last_switch=state["last_switch"],manual_until=state["manual_until"],
                                  same_region=peers, failover_only=True)
        reason = decision.reason
        if paused() or observe:
            reason = "本轮仅检测，保留当前线路。"
        elif decision.target and decision.target != inventory.current:
            try:
                control.switch(inventory,decision.target)
            except control.ControlError as err:
                reason = f"切换未确认：{err}"
                active = control.current_choice(inventory)
                if active != inventory.current:
                    record_external(active)
            else:
                origin = countries.get(active, "未知")
                dest = countries.get(decision.target, "未知")
                reason += f" · 出口地区 {origin} → {dest}"
                state.update(last_seen=decision.target,last_switch=now,
                             last_change={"ts":now,"old":inventory.current,"new":decision.target,"by":"自动优选","reason":reason})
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
        policies[state["context"]] = {k:state[k] for k in ("last_seen","last_change","manual_until","last_switch")}
        save_json("switch-policy.json",policies)
        view = {"preset":preset,"context":state["context"],"checked":now,"last_full":state["last_full"],"last_full_count":len(names),
                "group":inventory.group,"current":state["last_seen"],"manual_until":state["manual_until"],
                "checked_nodes":len(names) if full else len(candidates),"line_count":len(names),
                "full_ok":state.get("full_ok"),"skipped":dict(inventory.skipped),"warnings":list(inventory.warnings),
                "reason":reason,"last_change":state["last_change"],"table":table}
        primary = view["current"]
        view["trend"] = [sample for sample in state.get("trend", []) if now - sample["ts"] <= 3600]
        samples = state["history"].get(inventory.current, [])[-2:] if inventory.current in candidates else []
        if samples:
            value = (max(row[key] for row in samples for key in ENDPOINTS)
                     if all(row[key] is not None for row in samples for key in ENDPOINTS) else None)
            view["trend"].append({"ts":now, "seconds":value, "node":inventory.current})
        state["trend"] = view["trend"]
        view["stable_primary"] = True
        if owners:
            paths = relay_preference(inventory.nodes, owners, primary)
        else:
            relay = str(inventory.nodes.get(primary, {}).get("server", "")).casefold().rstrip(".")
            paths = {name: (str(cfg.get("server", "")).casefold().rstrip(".") == relay, True)
                     for name, cfg in inventory.nodes.items()}
        peers = region_peers(countries, primary)
        view["standby"] = standby_for(decision.stats, paths, primary, peers) if primary in inventory.nodes else None
        for row in table:
            row["signature"] = state["signatures"][row["name"]]
            row["country"] = countries.get(row["name"])
            if owners:
                row["source"] = inventory.source_labels[owners[row["name"]]]
        if peers:
            table.sort(key=lambda row: (not row["ready"], row["name"] not in peers, table_order(row)))
        save_json(scoped_file("state",preset),state)
        save_json(scoped_file("report",preset),view)
        if read_json("error.json").get("preset","gemini") == preset:
            (STATE / "error.json").unlink(missing_ok=True)
    print(f"{change_time(now)}  {PRESETS[preset].title}  {view['current']}  {reason}",flush=True)
    if ((quick or background or fault) and not observe and isinstance(inventory, subscription.Inventory)
            and primary == inventory.current and not decision.target and candidates):
        failed = all(len(state["history"][n]) >= 2 and all(
            any(row[k] is None for k in ENDPOINTS) for row in state["history"][n][-2:]) for n in candidates)
        if automatic_recovery(preset, candidates, routine=not (failed or fault)):
            return
    if preset == "claude" and not quick and not background:
        extra_checks(generation,names=names if full else candidates,refresh=force)


def extra_checks(generation, *, names=None, node=None, refresh=False, detail=False):
    import claude_checks

    def guard():
        if selection() != generation:
            raise TargetChanged()

    def stage(phase,done,total):
        guard()
        save_json("progress.json",{"kind":"claude-checks","preset":"claude","phase":phase,
                                  "done":done,"total":total,"started":started})

    guard()
    started = time.time()
    stage("读取 Claude 环境检测线路",0,0)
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
        return claude_checks.collect(inventory,names,previous,refresh=refresh,detail=detail,
                                     publish=lambda d:save_json(environment_file(),d),
                                     stage=stage,guard=guard)
    except TargetChanged:
        raise
    except Exception as exc:
        summary = str(exc) if isinstance(exc,control.ControlError) else type(exc).__name__
        previous = read_environment()
        previous.update(issue="专项检测未完成：" + summary,updated=time.time())
        save_json(environment_file(),previous)
        print(previous["issue"],file=sys.stderr,flush=True)
        return previous


def check_one_claude(node=None):
    with scan_lock() as acquired:
        if not acquired:
            print("已有检测在运行，请稍后补测。")
            return False
        try:
            data = extra_checks(selection(),node=node,refresh=True,detail=True)
        except TargetChanged:
            print("检测目标已改变，本次专项检测已结束。")
            return False
        if not data.get("issue"):
            name = node or data.get("desktop_choice")
            route = data.get("routes",{}).get(name,{})
            page = data.get("route_pages",{}).get(name,{})
            print(name or "所选线路",route.get("summary","尚无线路结果"))
            print("所选线路",page.get("summary","尚无检测结果"))
            print("桌面默认网络",data.get("browser_network",{}).get("summary","尚无检测结果"))
            print("本机浏览器",data.get("browser",{}).get("summary","尚无检测结果"))
        return not data.get("issue")


def run_scan(force=False, observe=False, preset=None, wait=False, scheduled=False, fault_generation=None, quick_generation=None, pool_target=None, dial_fault=False):
    fault = fault_generation is not None or dial_fault
    with scan_lock(wait=wait) as acquired:
        if not acquired:
            if not dial_fault:
                print("已有检测在运行。")
            return False
        single = None
        with settings_lock():
            generation = selection()
            inbox = STATE / "request-claude-check"
            request = STATE / "request-full"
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
                extra_checks(generation,node=single.get("node"),refresh=True,detail=True)
            elif quick_generation is not None:
                scan_target(target, generation, False, observe, quick=True)
            elif fault:
                scan_target(target, generation, False, observe, fault=True, dial_fault=dial_fault)
            elif pool_target is not None or (scheduled and subscription.enabled()):
                scan_target(target,generation,False,observe,background=True)
            else:
                scan_target(target,generation,manual,observe)
        except ManualScanQueued:
            print("后台检测已让位给手动全检。",flush=True)
        except TargetChanged:
            print("已切换检测目标，上一轮检测已结束。",flush=True)
        except (control.ControlError,RuntimeError,OSError,ValueError) as err:
            if (isinstance(err, control.ControlError) and (scheduled or fault) and not observe
                    and automatic_recovery(target, (), controller_down=True)):
                return True
            message = str(err) if isinstance(err,(control.ControlError,RuntimeError)) else type(err).__name__
            save_json("error.json",{"ts":time.time(),"preset":target,"message":message[:220]})
            raise
    return True


def watch_faults():
    from model_faults import ModelFaultTail

    tail = None
    watched = None
    attempts = {}
    next_check = 0
    while True:
        prefs = preferences()
        generation = selection() if scheduled_enabled() else None
        independent = generation is not None and subscription.enabled()
        watch_key = "independent" if independent else generation
        if not generation or (generation[0] != "gemini" and not independent) or not prefs["fault_checks"]:
            tail = watched = None
        elif watch_key != watched:
            tail = ModelFaultTail()
            watched = watch_key
            next_check = 0
        elif tail.poll() and time.monotonic() >= next_check:
            next_check = time.monotonic() + 120
            try:
                run_scan(fault_generation=generation, pool_target="gemini" if independent else None)
            except (control.ControlError, RuntimeError, OSError, ValueError) as err:
                print(f"Antigravity 快速复测未完成（{type(err).__name__}）", file=sys.stderr, flush=True)
        if independent:
            now = time.time()
            cadence = prefs["review_seconds"]
            due = []
            for service in PRESETS:
                report = read_json(scoped_file("report", service))
                last = max(report.get("checked", 0), attempts.get(service, 0))
                if now - last >= cadence:
                    due.append((last, service != generation[0], service, report.get("last_full",0)))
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
        time.sleep(2)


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
        rows = probe.measure({node["name"]:node}, resolve=lambda _:address, interface=iface,
                             rounds=2, preset=preset, engine=engine)
        return rows, ""
    except subscription.singbox.Unsupported as err:
        return [], "节点不兼容：" + str(err)
    except (RuntimeError, OSError, ValueError):
        return [], "探测内核未就绪"


def both_rounds_ok(rows):
    return len(rows) == 2 and all(row[key]["ok"] for row in rows for key in ENDPOINTS)


def live_service_ok(preset):
    # Exercise the same mixed port and domain rules the application actually uses.
    return all(probe._request("curl", subscription.proxy_port(), None, endpoint, TIMEOUT)["ok"]
               for endpoint in PRESETS[preset].endpoints)


def connection_activity():
    try:
        rows = subscription.api_get("/connections").get("connections") or []
    except control.ControlError:
        return {}
    return {row["id"]:(row.get("upload",0), row.get("download",0)) for row in rows if row.get("id")}


def reset_core_reports():
    save_json("core-compare.json", {})
    for key in PRESETS:
        (STATE / scoped_file("report",key)).unlink(missing_ok=True)
    (STATE / environment_file()).unlink(missing_ok=True)
    save_json("request-full", {"selection":list(selection())})


def auto_core_enabled():
    return subscription.enabled() and scheduled_enabled() and not paused() and preferences()["auto_core"]


def recovery_peers(doc, preset, current, now):
    state = read_json(scoped_file("state", preset))
    countries = fresh_countries(state, now)
    # A provider can update a route while keeping its display name.
    valid = {node["name"]:countries[node["name"]] for node in doc["nodes"]
             if node["name"] in countries and state.get("signatures", {}).get(node["name"]) == digest(node)}
    return region_peers(valid, current)


def automatic_recovery(preset, candidates, controller_down=False, routine=False):
    """Called only by a background scan that owns the scan lock."""
    if not auto_core_enabled():
        return False
    doc = subscription.load()
    old = subscription.engine_state()["name"]
    other = "sing-box" if old == "mihomo" else "mihomo"
    previous = read_json("core-recovery.json")
    now = time.time()
    event = dict(previous) if previous.get("subscription") == doc["id"] else {"subscription":doc["id"]}
    checks = event.setdefault("checks", {})
    failed_at = event.setdefault("failed_checks", {})
    if (now < event.get("retry_after",0) or now - failed_at.get(preset,0) < 90
            or (routine and now - checks.get(preset,0) < 300)):
        return False
    reports = {key:read_report(key) for key in PRESETS}
    if any(r.get("manual_until",0) > now for r in reports.values()):
        return False
    try:
        choices = subscription.group_choices()
    except control.ControlError:
        if not controller_down:
            return False
        choices = {g:reports[k].get("current") for k,g in subscription.GROUPS.items()}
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
    save_json("core-recovery.json", event)
    before = connection_activity()
    if live_service_ok(preset):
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
    save_json("core-recovery.json", event)
    iface = control._uplink({})
    for name in shortlist:
        node = eligible[name]
        address = comparison_address(node, iface)
        rows, _ = test_engine(other, node, iface, address, preset)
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
                rows, _ = test_engine(other, config, iface, relay, key)
                if both_rounds_ok(rows):
                    replacements[selector] = option
                    break
            else:
                return False
    if live_service_ok(preset):
        return False
    with settings_lock():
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
        after = connection_activity()
        if any(before.get(key) != counters for key,counters in after.items()):
            return False
        # Persist a cooldown even if a restart or its verification fails.
        event["retry_after"] = time.time() + 300
        save_json("core-recovery.json", event)
        try:
            subscription.change_engine(doc, other, choices, (group,name), replacements=replacements,
                                       verify=lambda: live_service_ok(preset) and all(
                                           live_service_ok(k) for k,g in subscription.GROUPS.items() if g in replacements))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
            event.update(last=time.time(), reason=str(err) if isinstance(err,RuntimeError) else "内核接管失败")
            save_json("core-recovery.json", event)
            raise
        event.update(last=time.time(), reason=f"{PRESETS[preset].title} 实际代理连续失败，已从 {old} 自动切换至 {other} · {name}")
        save_json("core-recovery.json", event)
        reset_core_reports()
    try:
        start_worker()
    except (OSError, subprocess.SubprocessError):
        print("已完成内核接管，等待后台任务更新排名。", file=sys.stderr, flush=True)
    return True


def desktop_operation(action, preset=None):
    import system_proxy
    if action == "guard":
        # systemd starts this after the service stops, including normal core handovers.
        if not system_proxy.backup():
            return ""
        time.sleep(10)
        with scan_lock(wait=True):
            if not system_proxy.backup():
                return ""
            try:
                subscription.desktop_ready()
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                return system_proxy.restore()
            system_proxy.sync_port()
        return ""
    if action == "status":
        return {"on":"已接管 GNOME 系统代理", "off":"尚未接管 GNOME 系统代理",
                "external":"系统代理已被其他程序修改"}[system_proxy.status()]
    with scan_lock(wait=True):
        if action in ("on", "off"):
            return system_proxy.set_enabled(action == "on")
        if action == "follow":
            subscription.set_general_follow(preset)
            return f"非大陆流量已跟随 {PRESETS[preset].title} 的当前线路。"
        raise ValueError("未知系统代理操作")


def core_operation(action, preset, target=None):
    """Compare identical nodes/endpoints, then allow an explicit, freshly verified handover."""
    with scan_lock(wait=True):
        doc = subscription.load()
        if not doc:
            raise control.ControlError("请先在独立模式添加订阅。")
        active = subscription.engine_state()["name"]
        other = "sing-box" if active == "mihomo" else "mihomo"
        try:
            choices = subscription.group_choices()
        except control.ControlError:
            # A stalled controller must not prevent isolated tests or recovery.
            choices = {group:read_report(key).get("current") for key,group in subscription.GROUPS.items()}
        group = subscription.GROUPS[preset]
        nodes = {n["name"]:n for n in doc["nodes"]}
        _, skipped = subscription.eligible_nodes(doc, other)
        node = target or choices.get(group) or next(iter(nodes))
        if node not in nodes:
            raise control.ControlError("所选节点已从订阅移除。")
        identity = dict(active=active, other=other, preset=preset, node=node,
                        subscription=doc["id"], signature=digest(doc["nodes"]), choices=choices)
        if action == "compare":
            save_json("core-compare.json", {})
            iface = control._uplink({})
            lines = [f"{PRESETS[preset].title} · {node}"]
            passed = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                address = comparison_address(nodes[node], iface)
                futures = {e:pool.submit(test_engine, e, nodes[node], iface, address, preset) for e in (active, other)}
                for engine, future in futures.items():
                    rows, error = future.result()
                    passed[engine] = both_rounds_ok(rows)
                    detail = []
                    for slot, label in zip(ENDPOINTS, PRESETS[preset].labels):
                        metrics = [r[slot] for r in rows]
                        if metrics:
                            detail.append(label + " " + " / ".join(
                                f"{m['seconds']:.2f}s" if m["ok"] else m["error"] for m in metrics))
                    lines.append(engine + " · " + (error or "，".join(detail)))
            if skipped:
                affected = [PRESETS[key].title for key,g in subscription.GROUPS.items() if choices.get(g) in skipped]
                if affected:
                    lines.append("这些服务的当前节点不兼容，接管时将改选可用节点：" + "、".join(affected))
                lines.append(f"{other} 将跳过 {len(skipped)} 条不兼容线路：" + "、".join(skipped))
            save_json("core-compare.json", dict(identity, checked=time.time(), passed=passed[other]))
            return "\n".join(lines)
        if action not in ("use", "restore"):
            raise ValueError("未知内核操作")
        if action == "restore" and active != "sing-box":
            raise control.ControlError("当前已使用 Mihomo。")
        if action == "use":
            record = read_json("core-compare.json")
            if (not record.get("passed") or not 0 <= time.time()-record.get("checked",0) <= 600
                    or any(record.get(k) != v for k,v in identity.items())):
                raise control.ControlError("请先对当前目标和节点复测，备用内核须连续两轮通过。")
        subscription.change_engine(doc, other, choices, (group, node) if action == "use" else None)
        with settings_lock():
            reset_core_reports()
            save_json("core-recovery.json", {"subscription":doc["id"], "retry_after":time.time()+preferences()["manual_seconds"],
                                             "last":time.time(),"reason":f"已手动切换至 {other}。"})
        message = f"已切换至 {other} · 127.0.0.1:{subscription.proxy_port()}"
        try:
            start_worker()
        except (OSError, subprocess.SubprocessError):
            message += "。后台复测未启动，可在服务页面手动检测。"
        return message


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
    with scan_lock(wait=True), subscription.source_lock():
        previous = subscription.load()
        warning = ""
        if action == "remove":
            doc = subscription.remove_source(label)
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
        elif action in ("import","import-clash"):
            address = control.active_subscription_url() if action == "import-clash" else url
            doc = subscription.activate(address, label)
        else:
            raise ValueError("未知订阅操作")
        if doc:
            message = (f"{len(doc['sources'])} 份订阅 · {len(doc['nodes'])} 条线路"
                       f" · 跳过 {doc['skipped']} 项。本地代理 127.0.0.1:{subscription.proxy_port()}")
            if warning:
                message += " · " + warning
            if not previous:
                import system_proxy
                try:
                    desktop_message = system_proxy.on_first_source()
                except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, system_proxy.GLib.Error):
                    desktop_message = "订阅已保存，系统代理设置未完成，可在「本地代理」重试。"
                if desktop_message:
                    message += " · " + desktop_message
        else:
            message = "已移除独立订阅。" + control.source_prompt()
        with settings_lock():
            if doc and (not previous or doc["id"] != previous["id"] or doc["nodes"] != previous["nodes"]):
                for name in PRESETS:
                    (STATE / scoped_file("report", name)).unlink(missing_ok=True)
                (STATE / environment_file()).unlink(missing_ok=True)
            preset = get_preset()
            save_json("target.json", {"preset":preset, "generation":uuid.uuid4().hex})
            for name in ("request-full", "request-claude-check", "error.json"):
                (STATE / name).unlink(missing_ok=True)
            if doc:
                save_json("request-full", {"selection":list(selection())})
        if doc:
            start_worker()
        return message


def select_node(target, generation, context, signature):
    # The UI runs this outside the GTK thread; finish any active scan first.
    with scan_lock(wait=True), settings_lock():
        if selection() != generation:
            raise control.ControlError("线路来源或检测目标已变化，请重新选择。")
        preset = generation[0]
        inventory = control.discover(preset=preset)
        state = sync_history(inventory, time.time(), preset)
        if (context != state["context"] or not signature or state["signatures"].get(target) != signature):
            raise control.ControlError("该线路的订阅配置已变化，请重新检测。")
        if inventory.current == target:
            return
        control.switch(inventory, target)
        now = time.time()
        hold = now + preferences()["manual_seconds"]
        change = {"ts":now, "old":inventory.current, "new":target, "by":"手动选择"}
        policy = dict(last_seen=target,last_switch=now,manual_until=hold,last_change=change)
        state.update(policy)
        shared = read_json("switch-policy.json")
        shared[context] = policy
        save_json("switch-policy.json",shared)
        save_json(scoped_file("state",preset),state)
        report = read_report(preset)
        if report.get("context") == context:
            report.update(current=target, manual_until=hold, last_change=change, standby=None,
                          reason=f"已手动选择线路，保护 {int((hold - now) / 60)} 分钟")
            save_json(scoped_file("report",preset),report)


def start_worker():
    subprocess.run(["systemctl","--user","start","--no-block","gemini-route.service"],check=True,timeout=10)


def request_full(preset=None):
    with settings_lock():
        active = selection()
        if preset is not None and preset != active[0]:
            raise RuntimeError("检测目标已变化，请重新开始检测。")
        request = {"selection":list(active), "id":uuid.uuid4().hex}
        save_json("request-full", request)
    try:
        start_worker()
    except (OSError, subprocess.SubprocessError):
        # The path unit can already have picked up the request. Remove only
        # our own unconsumed marker so a failed submission can be retried.
        with settings_lock():
            if queued_request("request-full") == request:
                (STATE / "request-full").unlink()
                raise


def status(all_rows=False,preset=None):
    target = preset or get_preset()
    r = read_report(target)
    print(f"检测目标  {PRESETS[target].title}    {'定时检测' if scheduled_enabled() else '手动检测'}")
    job = progress()
    if job:
        job_title = PRESETS[job.get("preset","gemini")].title
        print(f"{job_title}  {job['phase']}  {job['done']}/{job['total']}")
    err = read_json("error.json")
    if err and err.get("preset","gemini") == target:
        print("最近一次检测未完成：",err.get("message"))
    if subscription.enabled():
        if r.get("standby") and time.time() - r.get("checked", 0) <= ranking.PAIR_GAP_SECONDS:
            print("最近复核的备线 ", r["standby"])
        print(f"线路来源  导入的订阅    本地代理  127.0.0.1:{subscription.proxy_port()}")
    if not r.get("checked"):
        print("此目标尚无检测记录。")
        return
    current = next((row for row in r["table"] if row["name"] == r["current"]), None)
    current_status = f"（{row_status(current)}）" if current else ""
    print(f"上次检测时的线路  {r['current']}{current_status}    检测后自动换线  {'关闭' if paused() else '开启'}")
    print(f"最近全检  {change_time(r['last_full'])}    可测线路  {r['line_count']}    {r['reason']}")
    if target == "claude" and r.get("claude_checks"):
        info = r["claude_checks"]
        print("已检测线路出口",len(info.get("routes",{})),"条")
        page = info.get("route_pages",{}).get(r["current"],{})
        print("当前线路",page.get("summary","尚未补测"))
        for key,label in (("browser_network","桌面默认网络"),("browser","本机浏览器")):
            print(label,info.get(key,{}).get("summary","尚未检测"))
    left,right = PRESETS[target].labels
    for row in r["table"] if all_rows else r["table"][:8]:
        fmt = lambda value: "—" if value is None else f"{value:.2f}s"
        rate = '—' if row['rate'] is None else f"{row['rate']:.0%}"
        print(f"{row['name']}   {row_status(row)}   双端成功 {rate} / {row['samples']} 轮   "
              f"{left} P90 {fmt(row['gemini'])}   {right} P90 {fmt(row['antigravity'])}")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    # Keep the original selector key for older scripts, saved selections and reports.
    def preset_id(name):
        return "openai" if name == "gpt" else name

    preset_arg = dict(type=preset_id, choices=PRESETS, metavar="{gemini,claude,gpt}")
    sub=parser.add_subparsers(dest="command")
    p=sub.add_parser("subscription",help="管理独立代理的线路订阅")
    p.add_argument("action", choices=("import","import-file","import-qr","import-clash","refresh","remove","status"), default="status", nargs="?")
    p.add_argument("--file", help="本地 YAML 文件或二维码图片")
    p.add_argument("--name", help="添加时填写备注，更新或移除时指定订阅名称")
    p.add_argument("--all", action="store_true", help="import-clash 时导入本机所有远程订阅")
    p=sub.add_parser("desktop",help="GNOME 系统代理与非大陆流量分流")
    p.add_argument("action",choices=("status","on","off","follow","guard"))
    p.add_argument("--preset",**preset_arg)
    p=sub.add_parser("core",help="独立代理双内核复测与切换")
    p.add_argument("action", choices=("status","compare","use","restore"))
    p.add_argument("--preset",**preset_arg)
    p.add_argument("--node",help="指定订阅内的节点")
    sub.add_parser("gui",help="打开桌面窗口")
    sub.add_parser("watch-faults",help="在启用定时检测时监听 Antigravity 连接故障")
    p=sub.add_parser("status",help="查看实测排名")
    p.add_argument("--all",action="store_true")
    p.add_argument("--preset",**preset_arg)
    p=sub.add_parser("check",help="立即检测所有线路")
    p.add_argument("--observe",action="store_true",help="只测不切")
    p.add_argument("--preset",**preset_arg)
    p=sub.add_parser("target",help="查看或切换检测目标")
    p.add_argument("preset",nargs="?",**preset_arg)
    p=sub.add_parser("schedule",help="查看、开启或关闭定时检测")
    p.add_argument("setting",nargs="?",choices=("on","off"))
    p=sub.add_parser("claude-check",help="复测指定线路的出口、DNS、WebRTC 及本机浏览器环境")
    p.add_argument("--node",help="Clash 中的完整线路名，默认使用当前线路")
    for cmd,help_ in (("pause","仅检测，暂停自动切换线路"),("resume","允许检测后自动优选线路"),
                      ("tick","执行一次已启用的定时检测"),("worker","处理手动检测请求")):
        sub.add_parser(cmd,help=help_)
    args=parser.parse_args()
    if args.command == "desktop":
        if bool(args.preset) != (args.action == "follow"):
            parser.error("desktop follow 需要用 --preset 指定 AI 线路")
        try:
            print(desktop_operation(args.action,args.preset))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
            print(str(err) if isinstance(err,RuntimeError) else "桌面代理操作失败。",file=sys.stderr)
            return 1
        return
    if args.command == "core":
        if args.action == "status":
            print(subscription.engine_state()["name"] if subscription.enabled() else "尚未启用独立代理")
            return
        try:
            print(core_operation(args.action, args.preset or get_preset(), args.node))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as err:
            print(str(err) if isinstance(err, RuntimeError) else "内核操作失败。",file=sys.stderr)
            return 1
        return
    if args.command == "subscription":
        if bool(args.file) != (args.action in ("import-file","import-qr")):
            parser.error("import-file 和 import-qr 需要使用 --file 指定文件")
        if args.all and (args.action != "import-clash" or args.name):
            parser.error("订阅的 --all 仅用于 import-clash，不能与 --name 同用")
        if args.action == "status":
            doc = subscription.load()
            if doc:
                print(f"{len(doc['sources'])} 份订阅 · {len(doc['nodes'])} 条线路 · 127.0.0.1:{subscription.proxy_port()}")
                for src in doc["sources"]:
                    warning = subscription.refresh_warning(src)
                    print(f"{src['label']}　{len(src['nodes'])} 条　更新于 {change_time(src['updated'])}" + (" · " + warning if warning else ""))
            else:
                print(control.source_prompt())
            return
        try:
            url = args.file
            if args.action == "import":
                import getpass
                url = getpass.getpass("订阅链接：") if sys.stdin.isatty() else sys.stdin.readline().strip()
            if args.all:
                sources = control.clash_sources()
                if not sources:
                    raise control.ControlError("本机 Clash 没有可导入的远程订阅。")
                print(change_source("import-clash-list", [s.key for s in sources]))
            else:
                print(change_source(args.action, url, args.name))
        except (control.ControlError, ValueError, OSError, subprocess.SubprocessError) as err:
            print(str(err) if isinstance(err, control.ControlError) else "订阅操作未完成。", file=sys.stderr)
            return 1
        return
    if args.command=="watch-faults":
        return watch_faults()
    if args.command=="gui":
        import window
        return window.show()
    if args.command=="target":
        if args.preset:
            select_preset(args.preset)
        print("当前检测目标",PRESETS[get_preset()].title)
        return
    if args.command=="claude-check":
        return 0 if check_one_claude(args.node) else 2
    if args.command=="schedule":
        try:
            if args.setting:
                set_scheduled(args.setting == "on")
        except RuntimeError as err:
            print(err,file=sys.stderr)
            return 1
        print("定时检测已开启。" if scheduled_enabled() else "手动检测。")
        return
    if args.command in ("pause","resume"):
        set_paused(args.command=="pause")
        print("检测后将保留当前线路。" if paused() else "已允许检测后自动优选线路。")
        return
    if args.command in ("check","tick","worker"):
        target = getattr(args,"preset",None)
        observe = getattr(args,"observe",False)
        if target and target != get_preset() and not observe:
            parser.error("单次检测其他目标需要 --observe；要切换自动优选目标，请用 target")
        try:
            ran = run_scan(force=args.command=="check",observe=observe,preset=target,
                           wait=args.command=="worker",scheduled=args.command=="tick")
            return 0 if ran or args.command=="tick" else 2
        except (control.ControlError,RuntimeError,OSError,ValueError) as err:
            print("检测未完成：",read_json("error.json").get("message",type(err).__name__),file=sys.stderr)
            return 1
    else:
        status(getattr(args,"all",False),getattr(args,"preset",None))


if __name__=="__main__":
    sys.exit(main())
