"""Explicit power control for the desktop proxy and its background workers."""
from contextlib import contextmanager
import subprocess

import control
import platform_ops
import storage
import subscription


def _desktop_proxy():
    if platform_ops.IS_WINDOWS:
        import win_proxy
        return win_proxy
    import system_proxy
    return system_proxy


PATH_UNIT = "ferry.path"
TIMER_UNIT = "ferry.timer"


def managed_unit():
    if subscription.enabled():
        return subscription.UNIT
    if control.verge_configured():
        return PATH_UNIT
    return None


def runtime_state(unit):
    """Read the live proxy state (systemd on Linux, local supervisor on Windows)."""
    if platform_ops.IS_WINDOWS:
        import win_supervisor
        return win_supervisor.get_supervisor().runtime_state() if unit else "stopped"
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
    with platform_ops.lock_file(subscription.private_dir(subscription.directory()) / "power.lock"):
        yield


def units(*args):
    if platform_ops.IS_WINDOWS:
        return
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
    storage.request_scan_cancel()
    if platform_ops.IS_WINDOWS:
        attempt(subscription.write_private, "power.json", {"enabled": False})
        attempt(subscription.systemctl, "disable", "--now")
        attempt(_desktop_proxy().direct, force=subscription.enabled())
        root = storage.state_dir()
        for name in ("request-full", "request-claude-check"):
            attempt((root / name).unlink, missing_ok=True)
        if errors:
            raise control.ControlError("\n".join(dict.fromkeys(errors)))
        return

    attempt(units, "disable", "--now", PATH_UNIT, TIMER_UNIT)
    attempt(units, "stop", "ferry.service", "ferry-scheduled.service")
    with storage.scan_lock(wait=True), subscription.source_lock():
        stopped = attempt(subscription.systemctl, "disable", "--now")
        if stopped or runtime_state(subscription.UNIT) in ("stopped", "failed"):
            attempt(subscription.write_private, "power.json", {"enabled": False})
            attempt(_desktop_proxy().direct, force=subscription.enabled())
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
            storage.request_scan_cancel()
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
                    _desktop_proxy().claim()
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
