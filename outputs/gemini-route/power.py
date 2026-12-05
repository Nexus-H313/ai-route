"""Explicit power control for the desktop proxy and its background workers."""
import fcntl
from contextlib import contextmanager
import subprocess

import control
import storage
import subscription
import system_proxy


PATH_UNIT = "gemini-route.path"
TIMER_UNIT = "gemini-route.timer"


def managed_unit():
    if subscription.enabled():
        return subscription.UNIT
    if control.verge_configured():
        return PATH_UNIT
    return None


def runtime_state(unit):
    """Read the user manager's live state. The proxy is ready after ExecStartPost."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", "-p", "LoadState,ActiveState,SubState,MainPID", unit],
            capture_output=True, text=True, check=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if props.get("LoadState") != "loaded":
        return "unknown"
    active = props.get("ActiveState")
    if props.get("SubState") in ("auto-restart", "auto-restart-queued"):
        return "restarting"
    if active == "failed":
        return "failed"
    if active in ("active", "reloading", "refreshing"):
        pid = props.get("MainPID", "")
        if unit != subscription.UNIT or (pid.isdecimal() and int(pid) > 0):
            return "running"
        return "unknown"
    return {"activating": "starting", "deactivating": "stopping", "inactive": "stopped"}.get(active, "unknown")


@contextmanager
def operation_lock():
    with (subscription.private_dir(subscription.directory()) / "power.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def units(*args):
    try:
        subprocess.run(["systemctl", "--user", *args], check=True, timeout=30, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise control.ControlError("未能更新 Ferry 后台服务，请重试。") from exc


def stop_services():
    errors = []

    def attempt(action, *args, **kwargs):
        try:
            action(*args, **kwargs)
            return True
        except Exception as exc:
            errors.append(str(exc) if isinstance(exc, control.ControlError) else "未能完成代理清理。")
            return False

    # Stop the producers before taking the scan lock held by a full check.
    attempt(units, "disable", "--now", PATH_UNIT, TIMER_UNIT)
    attempt(units, "stop", "gemini-route.service", "gemini-route-scheduled.service")
    with storage.scan_lock(wait=True), subscription.source_lock():
        stopped = attempt(subscription.systemctl, "disable", "--now")
        if stopped or runtime_state(subscription.UNIT) in ("stopped", "failed"):
            attempt(subscription.write_private, "power.json", {"enabled": False})
            attempt(system_proxy.direct, force=subscription.enabled())
        root = storage.state_dir()
        for name in ("request-full", "request-claude-check"):
            attempt((root / name).unlink, missing_ok=True)
    if errors:
        raise control.ControlError("\n".join(dict.fromkeys(errors)))


def set_running(running):
    import route_tool as routes

    with operation_lock():
        if not running:
            stop_services()
            return

        rollback = False
        try:
            with storage.scan_lock(wait=True), subscription.source_lock():
                unit = managed_unit()
                if not unit:
                    raise control.ControlError("请先添加订阅，再启动代理。")
                state = runtime_state(unit)
                rollback = state != "running"
                if state in ("failed", "restarting"):
                    # An immediate retry must also clear systemd's start-rate limit.
                    units("reset-failed", unit)
                subscription.write_private("power.json", {"enabled": True})
                if unit == subscription.UNIT:
                    subscription.systemctl("enable", "--now")
                    subscription.wait_ready()
                    system_proxy.claim()
                units("enable", "--now", PATH_UNIT)
                if storage.scheduled_enabled():
                    units("enable", "--now", TIMER_UNIT)
                    if unit == subscription.UNIT and rollback and not storage.read_report(storage.get_preset()).get("checked"):
                        routes.request_full()
        except Exception as exc:
            if rollback:
                try:
                    stop_services()
                except Exception as cleanup:
                    raise control.ControlError(f"{exc}\n回退时也遇到了问题：{cleanup}") from exc
            raise
