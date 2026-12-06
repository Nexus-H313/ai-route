"""Single-process background supervisor for Windows (replaces systemd user units)."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

import control
import platform_ops
import storage
import subscription


class Supervisor:
    """Own the proxy core process and background workers inside the desktop app."""

    def __init__(self):
        self._lock = threading.RLock()
        self._proc = None
        self._config_path = None
        self._stop_workers = threading.Event()
        self._workers = []
        self._state = "stopped"
        self._worker_busy = threading.Lock()
        self._proxy_guard_stop = threading.Event()
        self._proxy_guard = None

    def runtime_state(self):
        with self._lock:
            if self._state in ("starting", "stopping"):
                return self._state
            if self._proc is not None and self._proc.poll() is None:
                return "running"
            if not subscription.stopped() and subscription.enabled() and self._proxy_guard and self._proxy_guard.is_alive():
                return "restarting"
            return "stopped"

    def _cleanup_config(self):
        if self._config_path is not None:
            try:
                Path(self._config_path).unlink(missing_ok=True)
            except OSError:
                pass
            self._config_path = None

    def _terminate_proc(self):
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        self._cleanup_config()

    def _spawn_core(self):
        doc = subscription.load()
        if not doc or subscription.stopped():
            return False
        state = subscription.ensure_controller_state()
        subscription.choose_port(state)
        info = subscription.current_uplink()
        subscription.write_private(subscription.UPLINK_FILE, info)
        suffix = ".json" if state["name"] == "sing-box" else ".yaml"
        fd, path = tempfile.mkstemp(prefix=".ferry-core-", suffix=suffix,
                                    dir=subscription.private_dir(subscription.directory()))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                subscription.write_config(handle, doc, state, uplink=info)
            args = subscription.core_args(path, state)
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=subscription.runtime_env(),
                **platform_ops.popen_kwargs(),
            )
        except BaseException:
            Path(path).unlink(missing_ok=True)
            raise
        self._proc = proc
        self._config_path = path
        return True

    def _wait_listener(self, port, timeout=6.0):
        """Ensure the mixed proxy TCP listener is actually accepting connections."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise control.ControlError("本地代理内核意外退出。")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    return
            except OSError:
                time.sleep(0.1)
        raise control.ControlError(f"独立代理端口 127.0.0.1:{port} 监听超时。")

    def start_proxy(self):
        with self._lock:
            self._state = "starting"
            self._proxy_guard_stop.set()
            self._terminate_proc()
            try:
                started = self._spawn_core()
                if not started:
                    self._state = "stopped"
                    return
                subscription.wait_ready()
                self._wait_listener(subscription.proxy_port())
                self._state = "running"
            except BaseException:
                self._terminate_proc()
                self._state = "failed"
                raise
            self._start_workers()

    def restart_proxy(self):
        self.start_proxy()

    def stop_proxy(self):
        with self._lock:
            self._state = "stopping"
            self._stop_workers.set()
            self._proxy_guard_stop.set()
            self._terminate_proc()
            self._state = "stopped"

    def _start_workers(self):
        self._stop_workers = threading.Event()
        self._proxy_guard_stop = threading.Event()
        stop = self._stop_workers

        def watch_core():
            while not self._proxy_guard_stop.wait(2):
                if subscription.stopped() or not subscription.enabled():
                    return
                with self._lock:
                    alive = self._proc is not None and self._proc.poll() is None
                    if not alive and self._state == "running":
                        try:
                            self._cleanup_config()
                            self._spawn_core()
                        except (OSError, control.ControlError, ValueError):
                            pass

        def watch_proxy_and_uplink():
            import win_proxy
            pending_uplink = None
            pending_ticks = 0
            while not stop.wait(2):
                if subscription.stopped() or not subscription.enabled():
                    continue
                try:
                    recorded = subscription.saved_uplink()
                    if recorded:
                        live = subscription.current_uplink()
                        if live == recorded:
                            pending_uplink = None
                            pending_ticks = 0
                        else:
                            if live == pending_uplink:
                                pending_ticks += 1
                            else:
                                pending_uplink = live
                                pending_ticks = 1
                            if pending_ticks >= 2:
                                subscription.reconcile_uplink()
                                pending_uplink = None
                                pending_ticks = 0
                except (control.ControlError, OSError, ValueError):
                    pass
                try:
                    win_proxy.claim(refresh_environment=False)
                except (control.ControlError, OSError, ValueError):
                    pass

        def run_connections():
            import connection_history
            try:
                connection_history.run(stop=stop)
            except Exception as err:
                print(f"连接记录后台结束：{type(err).__name__}", file=sys.stderr, flush=True)

        def run_faults():
            import route_tool
            try:
                route_tool.watch_faults(stop=stop)
            except Exception as err:
                print(f"定时检测后台结束：{type(err).__name__}", file=sys.stderr, flush=True)

        def run_dial_faults():
            import pool_faults
            listener = pool_faults.FaultListener()
            follower = threading.Thread(target=listener.follow, args=(stop,), daemon=True)
            follower.start()
            try:
                listener.run(stop)
            except Exception as err:
                print(f"拨号故障监听结束：{type(err).__name__}", file=sys.stderr, flush=True)

        self._proxy_guard = threading.Thread(target=watch_core, name="ferry-core-guard", daemon=True)
        self._proxy_guard.start()
        self._workers = []
        for target, name in (
            (watch_proxy_and_uplink, "ferry-win-proxy"),
            (run_connections, "ferry-connections"),
            (run_faults, "ferry-watch"),
            (run_dial_faults, "ferry-dial"),
        ):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._workers.append(thread)

    def wake_worker(self):
        def _run():
            if not self._worker_busy.acquire(blocking=False):
                return
            try:
                import route_tool
                route_tool.run_scan(wait=True)
            except Exception as err:
                print(f"检测任务未完成：{type(err).__name__}", file=sys.stderr, flush=True)
            finally:
                self._worker_busy.release()

        threading.Thread(target=_run, name="ferry-worker", daemon=True).start()

    def shutdown(self):
        self.stop_proxy()


_SUPERVISOR = Supervisor()


def get_supervisor():
    return _SUPERVISOR
