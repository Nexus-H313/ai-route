"""Sample the private proxy controller and keep a bounded local connection history."""
from collections import defaultdict
import ipaddress
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import subprocess
from threading import Event
import time

import control
import desktop_routes
import platform_ops
import storage
import subscription
import subscription_stats
from subscription_stats import started_at


FILE = "recent-connections.json"
MAX_ROWS = 500
MAX_AGE = 24 * 3600
LABELS = {subscription.GROUPS[key]: label for key, label in
          (("gemini", "Gemini"), ("claude", "Claude"), ("openai", "GPT/Codex"))}
COMPAT_PORT = 7890
UNKNOWN = ("未识别", "unknown")
RELAY = ("旧端口转发", "unknown")
PROC = re.compile(r'\("([^"]+)",pid=(\d+),')
_DELETED_SUFFIX = re.compile(r"\s+\(deleted\)$", re.IGNORECASE)


def app_name(path, fallback=""):
    if platform_ops.IS_WINDOWS:
        return platform_ops.win_app_name(path or fallback)
    clean_path = _DELETED_SUFFIX.sub("", (path or "").strip())
    clean_fallback = _DELETED_SUFFIX.sub("", (fallback or "").strip())
    name = os.path.basename(clean_path or clean_fallback)
    if not name:
        return ""
    parts = Path(clean_path).parts if clean_path else ()
    if any(p.lower() == "antigravity" or p.lower().startswith("antigravity-") for p in parts):
        return "Antigravity"
    return {"codex": "Codex", "chrome": "Chrome", "firefox": "Firefox",
            "chatgpt": "ChatGPT", "antigravity": "Antigravity", "agy": "Antigravity"}.get(name.lower(), name[:80])


def loopback_endpoint(endpoint):
    try:
        host, port = endpoint.rsplit(":", 1)
        ip = ipaddress.ip_address(host.strip("[]"))
        if ip.is_loopback or (getattr(ip, "ipv4_mapped", None) and ip.ipv4_mapped.is_loopback):
            return str(getattr(ip, "ipv4_mapped", None) or ip), int(port)
    except ValueError:
        pass
    return None


def socket_apps(lines, port, executable):
    proxy_endpoint = ("127.0.0.1", port)
    relay_endpoint = ("127.0.0.1", COMPAT_PORT)
    apps, clients = {}, {}
    outgoing, incoming = defaultdict(list), defaultdict(list)
    for line in lines:
        fields = line.split(None, 4)
        if len(fields) < 5:
            continue
        local, peer = map(loopback_endpoint, fields[2:4])
        owner = PROC.search(fields[4])
        if not (local and peer and owner):
            continue
        short, pid = owner.groups()
        path = executable(pid)
        name = app_name(path, short)
        relay = name.startswith("systemd-socket-")
        if peer == proxy_endpoint and not relay:
            apps[local] = (name, "process")
        elif peer == proxy_endpoint or (port != COMPAT_PORT and relay_endpoint in (peer, local)):
            sent = re.search(r'\bbytes_sent:(\d+)', fields[4])
            received = re.search(r'\bbytes_received:(\d+)', fields[4])
            if peer == proxy_endpoint and relay:
                apps[local] = RELAY
            if not sent or not received:
                continue
            tx, rx = int(sent[1]), int(received[1])
            if min(tx, rx) < 32 or tx + rx < 512:
                continue
            if peer == proxy_endpoint and relay:
                outgoing[pid, tx, rx].append(local)
            elif local == relay_endpoint and relay:
                incoming[pid, rx, tx].append(peer)
            elif peer == relay_endpoint and not relay:
                clients[local] = (name, tx, rx)
    # The relay owns both sockets. Require one unique inverse counter pair and
    # corroborate the byte counts on the original client before attributing it.
    for key, ports in outgoing.items():
        other = incoming.get(key, [])
        if len(other) == len(ports) == 1:
            client = clients.get(other[0])
            if client and client[1:] == key[1:]:
                apps[ports[0]] = (client[0], "inferred")
    return apps


def local_apps(port):
    if platform_ops.IS_WINDOWS:
        return platform_ops.win_local_apps(port, COMPAT_PORT)
    expr = f"( dport = :{port} or dport = :{COMPAT_PORT} or sport = :{COMPAT_PORT} )"
    try:
        lines = subprocess.run(["ss", "-HOnitp", "state", "established", expr],
                               check=True, capture_output=True, text=True, errors="replace", timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    paths = {}
    def executable(pid):
        if pid not in paths:
            try:
                paths[pid] = os.readlink(f"/proc/{pid}/exe")
            except OSError:
                paths[pid] = ""
        return paths[pid]
    return socket_apps(lines.splitlines(), port, executable)


def attribution(meta, apps):
    path = meta.get("processPath") or ""
    name = app_name(path, meta.get("process") or "")
    if name and not name.startswith("systemd-socket-"):
        return name, "process"
    if str(meta.get("network", "")).lower() == "tcp" and str(meta.get("type", "")).lower() != "tun":
        source = loopback_endpoint(f"{meta.get('sourceIP', '')}:{meta.get('sourcePort', '')}")
        if source in apps:
            return apps[source]
    return RELAY if name else UNKNOWN


def destination(meta):
    for value in (meta.get("host"), meta.get("destinationIP")):
        if isinstance(value, str) and re.fullmatch(r"[\w.:%-]{1,253}", value):
            return value
    return "未知目标"


class Catalog:
    def __init__(self):
        self.stamp = None
        self.owners = {}
        self.labels = {}
        self.names = set()
        self.web = desktop_routes.selector([])

    def refresh(self):
        path = subscription.directory() / "source.json"
        try:
            st = path.stat()
        except FileNotFoundError:
            self.stamp, self.names, self.web = None, set(), desktop_routes.selector([])
            self.owners, self.labels = {}, {}
            return
        stamp = (st.st_ino, st.st_mtime_ns)
        if stamp != self.stamp:
            doc = subscription.load()
            nodes = subscription.all_proxy_nodes(doc) if doc else []
            self.owners = dict(doc.get("web_owners", doc.get("owners", {})))
            self.labels = {s["id"]:s["label"] for s in doc.get("sources", [])}
            self.names = {node["name"] for node in nodes}
            self.web = desktop_routes.selector(nodes)
            self.stamp = stamp

    def describe(self, chain):
        group = next((LABELS[tag] for tag in chain if tag in LABELS), "")
        if self.web in chain:
            group = "普通 → " + group if group else "普通"
        for tag in chain:
            if tag in self.names:
                return group or "—", tag
        for tag, title in (("DIRECT", "直连"), ("REJECT", "拒绝")):
            if tag in chain:
                return group or "—", title
        return group or "—", "线路未确认"


def recent(rows, now):
    return sorted((row for row in rows if row["last"] >= now - MAX_AGE),
                  key=lambda row: (row["last"], row["started"], row["id"]), reverse=True)[:MAX_ROWS]


class History:
    def __init__(self, saved):
        self.rows = {(r["id"], r["start"]): r for r in saved.get("rows", [])}
        self.counters = {}

    def needs_socket_lookup(self, connections, retry):
        for conn in connections:
            key = conn.get("id"), conn.get("start") or ""
            row = self.rows.get(key)
            if row and row["basis"] != "unknown":
                continue
            if key in self.counters and not retry:
                continue
            meta = conn.get("metadata") or {}
            if (str(meta.get("network", "")).lower() == "tcp" and
                    str(meta.get("type", "")).lower() != "tun" and
                    loopback_endpoint(f"{meta.get('sourceIP', '')}:{meta.get('sourcePort', '')}") and
                    attribution(meta, {})[1] != "process"):
                return True
        return False

    def sample(self, connections, apps, catalog, now):
        counters = {}
        for conn in connections:
            if not conn.get("id"):
                continue
            meta = conn.get("metadata") or {}
            key = conn["id"], conn.get("start") or ""
            counts = (conn.get("upload", 0), conn.get("download", 0))
            counters[key] = counts
            row = self.rows.get(key)
            if row is None:
                start = started_at(key[1], now)
                row = self.rows[key] = dict(id=key[0], start=key[1], started=start, last=start,
                                            app=UNKNOWN[0], basis="unknown", route="线路未确认", group="—")
            if key in self.counters and counts != self.counters[key]:
                row["last"] = now
            app, basis = attribution(meta, apps)
            if basis == "process" or (row["basis"] == "unknown" and app != UNKNOWN[0]):
                row.update(app=app, basis=basis)
            group, route = catalog.describe(conn.get("chains") or [])
            if row["route"] == "线路未确认":
                row["route"] = route
            if row["group"] == "—":
                row["group"] = group
            host = destination(meta)
            if "host" not in row or host != "未知目标":
                row["host"] = host
        self.counters = counters
        for key, row in self.rows.items():
            row["active"] = key in counters
        rows = recent(self.rows.values(), now)
        self.rows = {(r["id"], r["start"]): r for r in rows}
        return rows


def run(stop=None):
    if stop is None:
        stop = Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
    try:
        saved = storage.read_json(FILE)
    except ValueError:
        saved = {}
    history = History(saved)
    catalog = Catalog()
    recorder = None
    retry_stats = 0
    last_lookup = 0
    last_write = 0
    last_state = None
    while not stop.is_set():
        now = int(time.time())
        try:
            catalog.refresh()
            connections = subscription.api_get("/connections")["connections"] or []
            apps = {}
            if history.needs_socket_lookup(connections, retry=now - last_lookup >= 5):
                apps = local_apps(subscription.proxy_port())
                last_lookup = now
            rows = history.sample(connections, apps, catalog, now)
            online = True
        except (OSError, control.ControlError, ValueError, KeyError):
            rows = recent(history.rows.values(), now)
            online = False
        if now >= retry_stats:
            try:
                if recorder is None:
                    recorder = subscription_stats.Recorder()
                recorder.sync_tests(catalog, time.time())
                if online and catalog.labels:
                    app_lookup = {key: row.get("app", "") for key, row in history.rows.items()}
                    recorder.observe(connections, catalog, now, app_lookup=app_lookup)
            except (OSError, sqlite3.Error, ValueError) as exc:
                if recorder is not None:
                    recorder.close()
                recorder = None
                retry_stats = now + 15
                print("订阅统计将自动重试", type(exc).__name__, file=sys.stderr, flush=True)
        # Idle controllers need only a heartbeat. Busy ones publish in batches.
        state = (online, tuple((row["id"], row["start"], row["last"], row["active"], row["host"],
                                row["app"], row["basis"], row["route"], row["group"]) for row in rows))
        if (state != last_state and now - last_write >= 2) or now - last_write >= 10:
            storage.save_json(FILE, dict(checked=now, online=online, rows=rows))
            last_state, last_write = state, now
        stop.wait(1 if online else 3)
    if recorder is not None:
        recorder.close()
    storage.save_json(FILE, dict(checked=int(time.time()), online=False,
                                    rows=recent(history.rows.values(), int(time.time()))))


if __name__ == "__main__":
    run()
