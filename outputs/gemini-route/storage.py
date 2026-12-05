"""Local state persistence, locking, preferences and report helpers."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid

import ranking
import subscription
from targets import PRESETS

DEFAULT_STATE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "gemini-route"
STATE = DEFAULT_STATE

# The first entry is also the default for installations without this file.
PREFERENCE_CHOICES = {
    "fault_checks": (True, False),
    "auto_core": (True, False),
    "review_seconds": (60, 120, 300),
    "full_seconds": (3600, 1800, 7200),
    "manual_seconds": (3600, 1800, 900),
    "theme": ("system", "light", "dark"),
}


def state_dir():
    """Return the active state directory, honoring test patches on route_tool.STATE."""
    rt = sys.modules.get("route_tool")
    if rt is not None and getattr(rt, "STATE", DEFAULT_STATE) != DEFAULT_STATE:
        return rt.STATE
    return STATE


def read_json(name):
    try:
        return json.loads((state_dir() / name).read_text())
    except FileNotFoundError:
        return {}


def save_json(name, data):
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as f:
        try:
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            Path(f.name).unlink(missing_ok=True)
            raise
    os.replace(f.name, root / name)


@contextlib.contextmanager
def settings_lock(wait=True):
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "settings.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextlib.contextmanager
def scan_lock(wait=False):
    root = state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / "scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            (root / "progress.json").unlink(missing_ok=True)


def progress():
    """A killed worker releases its lock, so stale progress is never shown."""
    lock_path = state_dir() / "scan.lock"
    if not lock_path.exists():
        return {}
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return read_json("progress.json")
    return {}


def selection():
    prefs = read_json("target.json")
    name = prefs.get("preset", "gemini")
    if name not in PRESETS:
        raise ValueError("检测目标无效")
    return name, prefs.get("generation", "initial")


def get_preset():
    return selection()[0]


def scoped_file(kind, preset):
    if preset not in PRESETS:
        raise ValueError("检测目标无效")
    if subscription.enabled():
        kind = "imported-" + kind
    return f"{kind}.json" if preset == "gemini" else f"{kind}-{preset}.json"


def environment_file():
    return "imported-claude-environment.json" if subscription.enabled() else "claude-environment.json"


def read_environment():
    from claude_checks import upgrade_cached_labels
    return upgrade_cached_labels(read_json(environment_file()))


def change_time(value):
    return time.strftime("%m-%d %H:%M", time.localtime(value)) if value else "—"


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


def read_report(preset):
    report = read_json(scoped_file("report", preset))
    # Earlier reports appended actionable errors to the decision narrative.
    if report.get("reason") and "switch_error" not in report:
        for part in report["reason"].split(" · "):
            if part.startswith("切换未确认："):
                report["switch_error"] = part
            if part.endswith("更新失败，沿用缓存") or part == "订阅更新未完成，沿用已保存的线路":
                report["refresh_warning"] = part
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
            report.update(preset=preset, claude_checks=checks)
        elif checks.get("issue"):
            report.update(preset=preset, claude_checks={k: checks[k] for k in ("issue", "updated") if k in checks})
    return report


def claude_check_status():
    rt = sys.modules.get("route_tool")
    read_progress = getattr(rt, "progress", progress) if rt is not None else progress
    if read_progress().get("kind") == "claude-checks":
        return "running"
    if (state_dir() / "request-claude-check").exists():
        return "queued"
    return "idle"


def claude_checks_pending():
    return claude_check_status() != "idle"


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
        save_json("target.json", {"preset": preset, "generation": uuid.uuid4().hex})
        root = state_dir()
        for name in ("request-full", "request-claude-check"):
            (root / name).unlink(missing_ok=True)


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


def paused():
    return (state_dir() / "paused").exists()


def set_paused(value):
    with settings_lock():
        marker = state_dir() / "paused"
        if value:
            marker.touch(mode=0o600)
        else:
            marker.unlink(missing_ok=True)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
