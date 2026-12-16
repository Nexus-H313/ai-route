"""Local evidence for comparing independent subscription providers."""
from collections import defaultdict
from datetime import date, datetime, timedelta
import math
import re
import sqlite3

import storage
import subscription
from targets import slot_values


DATABASE = "subscription-stats.sqlite3"
SERVICES = {"gemini": "Gemini", "claude": "Claude", "openai": "GPT/Codex"}
APP_SCOPES = {**SERVICES, "ordinary": "普通流量"}
UNKNOWN_APPS = frozenset({"", "未识别", "旧端口转发"})
MIN_ROUNDS = 10
RETENTION = 30


def started_at(value, now):
    try:
        iso = value.replace("Z", "+00:00")
        # Python 3.10 only accepts fractions with three or six digits.
        iso = re.sub(r"(?<=:\d{2})\.(\d+)", lambda m: "." + m[1][:6].ljust(6, "0"), iso, count=1)
        return min(now, int(datetime.fromisoformat(iso).timestamp()))
    except (AttributeError, ValueError, OverflowError, OSError):
        return now


def first_day(now, days):
    return (date.fromtimestamp(now) - timedelta(days=days - 1)).isoformat()


class Recorder:
    def __init__(self):
        root = storage.state_dir()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(root / DATABASE, timeout=1)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, label TEXT, present INTEGER);
            CREATE TABLE IF NOT EXISTS probes(day TEXT, owner TEXT, service TEXT, node TEXT,
                ts REAL, ok INTEGER, PRIMARY KEY(owner,service,node,ts)) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS probe_days ON probes(day);
            CREATE TABLE IF NOT EXISTS usage(day TEXT, owner TEXT, service TEXT, connections INTEGER, bytes INTEGER,
                PRIMARY KEY(day,owner,service)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS active(id TEXT, start TEXT, owner TEXT, service TEXT,
                upload INTEGER, download INTEGER, PRIMARY KEY(id,start)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS app_usage(day TEXT, app TEXT, service TEXT,
                connections INTEGER, upload INTEGER, download INTEGER,
                PRIMARY KEY(day,app,service)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS active_apps(id TEXT, start TEXT, app TEXT,
                PRIMARY KEY(id,start)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value INTEGER);
        """)
        self.active = {(i, s): (o, g, u, d) for i, s, o, g, u, d in self.db.execute("SELECT * FROM active")}
        self.active_apps = {(i, s): a for i, s, a in self.db.execute("SELECT * FROM active_apps")}
        self.catalog_stamp = object()
        self.scan_stamps = {}
        self.day = None

    def sync_tests(self, catalog, now):
        today = first_day(now, 1)
        cutoff = first_day(now, RETENTION)
        with self.db:
            if self.day != today:
                self.db.execute("DELETE FROM probes WHERE day < ?", (cutoff,))
                self.db.execute("DELETE FROM usage WHERE day < ?", (cutoff,))
                self.db.execute("DELETE FROM app_usage WHERE day < ?", (cutoff,))
            if self.catalog_stamp != catalog.stamp:
                self.db.execute("UPDATE sources SET present=0 WHERE present=1")
                self.db.executemany("INSERT INTO sources VALUES(?,?,1) ON CONFLICT(id) DO UPDATE "
                                    "SET label=excluded.label,present=1", catalog.labels.items())
        self.catalog_stamp, self.day = catalog.stamp, today
        if not catalog.labels:
            return
        for service in SERVICES:
            filename = storage.scoped_file("state", service)
            if not filename.startswith("imported-"):
                continue
            try:
                st = (storage.state_dir() / filename).stat()
            except FileNotFoundError:
                continue
            stamp = (st.st_ino, st.st_mtime_ns)
            if self.scan_stamps.get(service) == stamp:
                continue
            state = storage.read_json(filename)
            samples = []
            for name, rounds in state.get("history", {}).items():
                owner = state.get("owners", {}).get(name)
                if not owner:
                    continue
                for row in rounds:
                    ts = row.get("ts")
                    if not isinstance(ts, (float, int)) or not now - 31 * 86400 <= ts <= now:
                        continue
                    values = slot_values(row)
                    if values is None:
                        continue
                    if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v) or v < 0)
                           for v in values):
                        continue
                    day = date.fromtimestamp(ts).isoformat()
                    if day >= cutoff:
                        samples.append((day, owner, service, name, ts, int(None not in values)))
            with self.db:
                self.db.executemany("INSERT OR IGNORE INTO probes VALUES(?,?,?,?,?,?)", samples)
            self.scan_stamps[service] = stamp

    def observe(self, connections, catalog, now, app_lookup=None):
        day = first_day(now, 1)
        current = {}
        current_apps = {}
        increments = defaultdict(lambda: [0, 0])
        app_increments = defaultdict(lambda: [0, 0, 0])
        changed = []
        changed_apps = []
        began = self.db.execute("SELECT value FROM metadata WHERE key='began'").fetchone()
        app_began = self.db.execute("SELECT value FROM metadata WHERE key='app_began'").fetchone()
        since = began[0] if began else now
        for c in connections:
            if not c.get("id"):
                continue
            key = c["id"], c.get("start") or ""
            if key in current:
                continue
            previous = self.active.get(key)
            prev_app = self.active_apps.get(key)
            if previous:
                owner, service, up, down = previous
            else:
                chain = c.get("chains") or []
                owner = next((catalog.owners[n] for n in chain if n in catalog.owners), None)
                if not owner:
                    continue
                service = "ordinary"
                if catalog.web not in chain:
                    service = next((k for k, tag in subscription.GROUPS.items() if tag in chain), "ordinary")
            looked_up = app_lookup.get(key) if isinstance(app_lookup, dict) else c.get("app")
            looked_up = str(looked_up or "").strip()[:80]
            if prev_app and prev_app not in UNKNOWN_APPS:
                app = prev_app
            elif looked_up and looked_up not in UNKNOWN_APPS:
                app = looked_up
            else:
                app = prev_app or looked_up or "未识别"
            upload, download = (max(0, int(c.get(k) or 0)) for k in ("upload", "download"))
            current[key] = (owner, service, upload, download)
            current_apps[key] = app
            if prev_app != app:
                changed_apps.append((*key, app))
            if previous == current[key]:
                continue
            if not previous:
                increments[owner, service][0] += 1
                app_increments[app, service][0] += 1
                # Already open at installation: count only bytes observed from now on.
                old = not key[1] or started_at(key[1], now) < since or not began
                up, down = (upload, download) if old else (0, 0)
            dup = max(0, upload - up)
            ddown = max(0, download - down)
            increments[owner, service][1] += dup + ddown
            app_increments[app, service][1] += dup
            app_increments[app, service][2] += ddown
            changed.append((*key, *current[key]))
        with self.db:
            if not began:
                self.db.execute("INSERT INTO metadata VALUES('began',?)", (now,))
            if not app_began:
                self.db.execute("INSERT INTO metadata VALUES('app_began',?)", (now,))
            self.db.executemany("INSERT INTO usage VALUES(?,?,?,?,?) ON CONFLICT(day,owner,service) DO UPDATE "
                                "SET connections=connections+excluded.connections,bytes=bytes+excluded.bytes",
                                ((day, o, s, n, b) for (o,s),(n,b) in increments.items()))
            self.db.executemany("INSERT INTO app_usage VALUES(?,?,?,?,?,?) ON CONFLICT(day,app,service) DO UPDATE "
                                "SET connections=connections+excluded.connections,"
                                "upload=upload+excluded.upload,download=download+excluded.download",
                                ((day, a, s, n, u, d) for (a, s), (n, u, d) in app_increments.items()))
            self.db.executemany("INSERT OR REPLACE INTO active VALUES(?,?,?,?,?,?)", changed)
            self.db.executemany("DELETE FROM active WHERE id=? AND start=?", self.active.keys()-current.keys())
            self.db.executemany("INSERT OR REPLACE INTO active_apps VALUES(?,?,?)", changed_apps)
            self.db.executemany("DELETE FROM active_apps WHERE id=? AND start=?", self.active_apps.keys()-current_apps.keys())
        self.active = current
        self.active_apps = current_apps

    def close(self):
        self.db.close()


def report(days, service, now):
    """Read a consistent snapshot; each tested node and each service carries equal weight."""
    path = storage.state_dir() / DATABASE
    if not path.exists():
        return [], None
    where = "day BETWEEN ? AND ?"
    args = [first_day(now, days), first_day(now, 1)]
    if service in SERVICES:
        where += " AND service=?"
        args.append(service)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)
    try:
        db.execute("BEGIN")
        rows = {o: dict(id=o, label=label, connections=0, bytes=0, rounds=0, days=0, nodes=0, rate=None,
                        eligible=False) for o, label in db.execute("SELECT id,label FROM sources WHERE present=1")}
        by_service = defaultdict(list)
        for o, svc, total, rate in db.execute(f"""
                SELECT owner,service,SUM(n),AVG(rate) FROM
                  (SELECT owner,service,node,COUNT(*) n,AVG(ok) rate FROM probes WHERE {where}
                   GROUP BY owner,service,node)
                GROUP BY owner,service""", args):
            if o in rows:
                by_service[o].append((total,rate))
                rows[o]["rounds"] += total
        expected = 1 if service in SERVICES else len(SERVICES)
        for o, scores in by_service.items():
            rows[o]["rate"] = sum(rate for _, rate in scores)/len(scores)
            rows[o]["eligible"] = len(scores) == expected and all(n >= MIN_ROUNDS for n,_ in scores)
        for o, days_seen, nodes in db.execute(f"SELECT owner,COUNT(DISTINCT day),COUNT(DISTINCT node) FROM probes "
                                               f"WHERE {where} GROUP BY owner", args):
            if o in rows:
                rows[o].update(days=days_seen, nodes=nodes)
        for o, n, b in db.execute(f"SELECT owner,SUM(connections),SUM(bytes) FROM usage WHERE {where} GROUP BY owner", args):
            if o in rows:
                rows[o].update(connections=n, bytes=b)
        began = db.execute("SELECT value FROM metadata WHERE key='began'").fetchone()
        return list(rows.values()), began[0] if began else None
    finally:
        db.close()


def app_report(days, service, now):
    """Aggregate proxied upload, download and connection counts per application."""
    path = storage.state_dir() / DATABASE
    if not path.exists():
        return [], None
    where = "day BETWEEN ? AND ?"
    args = [first_day(now, days), first_day(now, 1)]
    if service in APP_SCOPES:
        where += " AND service=?"
        args.append(service)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.5)
    try:
        db.execute("BEGIN")
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_usage'"
        ).fetchone()
        if not has_table:
            return [], None
        raw = list(db.execute(
            f"SELECT app, SUM(connections), SUM(upload), SUM(download) "
            f"FROM app_usage WHERE {where} GROUP BY app",
            args,
        ))
        total_bytes = sum((up or 0) + (down or 0) for _, _, up, down in raw)
        rows = []
        for app, connections, up, down in raw:
            up = int(up or 0)
            down = int(down or 0)
            total = up + down
            rows.append(dict(
                app=app,
                connections=int(connections or 0),
                upload=up,
                download=down,
                bytes=total,
                share=(total / total_bytes) if total_bytes > 0 else 0.0,
            ))
        meta = dict(db.execute("SELECT key, value FROM metadata WHERE key IN ('app_began','began')"))
        began = meta.get("app_began") or meta.get("began")
        return rows, began
    finally:
        db.close()
