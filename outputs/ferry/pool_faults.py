"""Trigger a focused route review from an actual independent-proxy dial failure."""
import http.client
import json
import os
import socket
import subprocess
import re
from selectors import DefaultSelector, EVENT_READ
import threading
import time

import control
import platform_ops
import storage
import subscription

# Match the bundled core's TCP dial warnings for our explicit AI domain rules.
# MATCH traffic also uses the default selector; it must never trigger an AI review.
_DIAL = re.compile(r"^\[TCP\] dial (\S+) \(match DomainSuffix/([^()\s]+)\) .+? --> ([-.a-zA-Z0-9]+):443 error: ")
_SING_DIAL = re.compile(r"^\[\d+ [^\]]+\] connection: open connection to ([-.a-zA-Z0-9]+):443 using outbound/")
_GROUPS = {group: service for service, group in subscription.GROUPS.items()}


def failed_service(event):
    if not isinstance(event, dict):
        return None
    payload = event.get("payload")
    if not isinstance(payload, str):
        return None
    if event.get("type") == "error":
        match = _SING_DIAL.match(payload)
        if match:
            host = match[1].lower().rstrip(".")
            return next((key for key, domains in subscription.SERVICE_DOMAINS.items()
                         if any(host == d or host.endswith("." + d) for d in domains)), None)
    if event.get("type") != "warning":
        return None
    match = _DIAL.match(payload)
    if not match:
        return None
    group, suffix, host = match.groups()
    service = _GROUPS.get(group)
    host = host.lower().rstrip(".")
    if (service and suffix in subscription.SERVICE_DOMAINS[service]
            and (host == suffix or host.endswith("." + suffix))):
        return service
    return None


class FaultListener:
    """Store only a service name and its last event time; never log request data."""

    def __init__(self):
        self.pending = {}
        self.lock = threading.Lock()
        self.changed = threading.Event()

    def record(self, event):
        service = failed_service(event)
        if service:
            with self.lock:
                self.pending[service] = time.monotonic()
            self.changed.set()

    def _follow_http(self, state, stop):
        conn = http.client.HTTPConnection("127.0.0.1", state["port"], timeout=1.0)
        try:
            conn.request("GET", "/logs?level=warning",
                         headers={"Authorization": "Bearer " + state["secret"]})
            response = conn.getresponse()
            if response.status != 200:
                return
            pending = b""
            check_settings = time.monotonic() + 2
            while not stop.is_set():
                if time.monotonic() >= check_settings:
                    if (not subscription.enabled() or not storage.scheduled_enabled()
                            or not storage.preferences()["fault_checks"]):
                        break
                    check_settings = time.monotonic() + 2
                try:
                    chunk = response.read1(8192)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                lines = (pending + chunk).split(b"\n")
                pending = lines.pop()
                if len(pending) > 65536:
                    break
                for raw in lines:
                    if 0 < len(raw) <= 65536:
                        try:
                            self.record(json.loads(raw))
                        except ValueError:
                            pass
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            conn.close()

    def follow(self, stop):
        while not stop.is_set():
            if (not subscription.enabled() or not storage.scheduled_enabled()
                    or not storage.preferences()["fault_checks"]):
                stop.wait(2)
                continue
            state = subscription.engine_state()
            if platform_ops.IS_WINDOWS:
                if state.get("port") and state.get("secret"):
                    self._follow_http(state, stop)
                stop.wait(1)
                continue
            credential = None
            if state["name"] == "sing-box":
                args = ["--config", "-", f"http://127.0.0.1:{state['port']}/logs?level=warning"]
                credential = ('header = "Authorization: Bearer ' + state["secret"] + '"\n').encode()
            elif subscription.sock_path().is_socket():
                args = ["--unix-socket", str(subscription.sock_path()), "http://localhost/logs?level=warning"]
            else:
                stop.wait(2)
                continue
            env = dict(os.environ)
            env["NO_PROXY"] = env["no_proxy"] = "*"
            try:
                # The core exposes newline-delimited JSON over local HTTP. Poll
                # the child only for shutdown; a quiet log stays subscribed.
                with subprocess.Popen(["curl", "-q", "-fsSN", *args], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, bufsize=0, **platform_ops.popen_kwargs()) as reader:
                    try:
                        if credential:
                            reader.stdin.write(credential)
                        reader.stdin.close()
                        with DefaultSelector() as selector:
                            selector.register(reader.stdout, EVENT_READ)
                            pending = b""
                            check_settings = time.monotonic() + 2
                            while not stop.is_set():
                                if time.monotonic() >= check_settings:
                                    if (not subscription.enabled() or not storage.scheduled_enabled()
                                            or not storage.preferences()["fault_checks"]):
                                        break
                                    check_settings = time.monotonic() + 2
                                if not selector.select(.5):
                                    continue
                                chunk = os.read(reader.stdout.fileno(), 8192)
                                if not chunk:
                                    break
                                lines = (pending + chunk).split(b"\n")
                                pending = lines.pop()
                                if len(pending) > 65536:
                                    break
                                for raw in lines:
                                    if 0 < len(raw) <= 65536:
                                        self.record(json.loads(raw))
                    finally:
                        reader.terminate()
            except (OSError, ValueError):
                pass
            stop.wait(1)

    def run(self, stop):
        import route_tool as routes

        cooldown = {}
        while not stop.is_set():
            self.changed.wait(.5)
            self.changed.clear()
            now = time.monotonic()
            with self.lock:
                for key, stamp in list(self.pending.items()):
                    if now - stamp > 90 or stamp < cooldown.get(key, 0):
                        del self.pending[key]
                due = sorted(self.pending.items(), key=lambda pair:pair[1])
            for key, _ in due:
                if not routes.scheduled_enabled() or not routes.preferences()["fault_checks"] or not subscription.enabled():
                    with self.lock:
                        self.pending.clear()
                    break
                if not storage.service_check_enabled(key):
                    with self.lock:
                        self.pending.pop(key, None)
                    continue
                try:
                    ran = routes.run_scan(scheduled=True, pool_target=key, dial_fault=True)
                except (control.ControlError, RuntimeError, OSError, ValueError):
                    ran = True  # run_scan records the sanitized error; avoid retry storms.
                if not ran:
                    stop.wait(.5)
                    break  # Another scan owns the lock. Keep the signal for a retry.
                cooldown[key] = time.monotonic() + 30
                with self.lock:
                    self.pending.pop(key, None)


def main():
    stop = threading.Event()
    listener = FaultListener()
    thread = threading.Thread(target=listener.follow, args=(stop,), daemon=True)
    thread.start()
    try:
        listener.run(stop)
    finally:
        stop.set()


if __name__ == "__main__":
    main()
