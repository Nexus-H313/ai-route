"""Cold, anonymous HTTPS probes through isolated Mihomo listeners (Linux)."""

import concurrent.futures
import contextlib
import http.client
import ipaddress
import json
import os
import random
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Mapping

import yaml


import core_runtime
import platform_ops
import singbox
from pathlib import Path
from targets import DEFAULT_PRESET, PRESETS, validate


def _uplink():
    if platform_ops.IS_WINDOWS:
        iface, _ = platform_ops.win_uplink_and_dns()
        if iface:
            return iface
        raise RuntimeError("找不到可用于节点探测的默认出口")
    for family in ("-4", "-6"):
        try:
            raw = subprocess.check_output(["ip", "-j", family, "route", "show", "table", "main",
                                           "default"], timeout=5, stderr=subprocess.DEVNULL)
            routes = [r for r in json.loads(raw) if r.get("dev") and r["dev"] != "lo"
                      and not {"linkdown", "dead"}.intersection(r.get("flags", []))]
            if routes:
                return min(routes, key=lambda r: int(r.get("metric", 0)))["dev"]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    raise RuntimeError("找不到可用于节点探测的默认出口")


def _resolve_api(socket_path, host):
    for qtype, rtype in (("A", 1), ("AAAA", 28)):
        query = urllib.parse.urlencode({"name": host, "type": qtype})
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(5)
            sock.connect(os.fspath(socket_path))
            client = http.client.HTTPConnection("localhost")
            client.sock = sock
            try:
                client.request("GET", "/dns/query?" + query)
                response = client.getresponse()
                if response.status != 200:
                    raise ValueError("DNS")
                answers = json.load(response).get("Answer", [])
            finally:
                client.close()
        match = next((a["data"] for a in answers if a.get("type") == rtype), None)
        if match:
            return match
    raise StopIteration


def _address(host, resolver):
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = ipaddress.ip_address(resolver(host))
    if addr.is_unspecified or addr.is_loopback or addr.is_multicast or (
            addr.version == 4 and addr in ipaddress.ip_network("198.18.0.0/15")):
        raise ValueError("node address cannot be used on the physical uplink")
    return str(addr)


def _prepare(nodes, resolver, workers, *, cancelled=None):
    """Keep the original server hostname and pin its real address in Mihomo hosts.

    This preserves implicit TLS SNI, WebSocket Host and protocol-specific peer
    names while preventing the desktop's Fake-IP resolver from looping our dial.
    """
    valid = {}
    failed = {}
    for name, source in nodes.items():
        if not isinstance(source, Mapping) or not source.get("type") or not source.get("server"):
            failed[name] = "missing-node-config"
        elif source.get("dialer-proxy"):
            # Reproducing a multi-hop dependency requires its complete chain.
            failed[name] = "chained-node-unsupported"
        else:
            valid[name] = dict(source)
    hosts = {n["server"] for n in valid.values()}
    addresses = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(_address, h, resolver): h for h in hosts}
        pending = set(futures)
        while pending:
            if cancelled and cancelled():
                for fut in pending:
                    fut.cancel()
                raise ScanCancelled()
            done, pending = concurrent.futures.wait(
                pending, timeout=0.15 if cancelled else None,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in done:
                host = futures[future]
                try:
                    addresses[host] = future.result()
                except (OSError, ValueError, RuntimeError, StopIteration, KeyError, TypeError,
                        http.client.HTTPException, subprocess.SubprocessError):
                    pass
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    for name, n in list(valid.items()):
        if n["server"] not in addresses:
            failed[name] = "relay-dns"
            del valid[name]
    return valid, failed, addresses


class _CoreRejected(Exception):
    pass


class ScanCancelled(Exception):
    pass


def _mihomo_probes(nodes, addresses, ports, token, interface):
    configs, listeners = [], []
    for i, (name, node) in enumerate(nodes.items()):
        port = ports[name]
        alias = f"route-{i}"
        proxy = dict(node, name=alias)
        if interface:
            proxy["interface-name"] = interface
        # Local probes must leave on the selected physical uplink.
        proxy.pop("routing-mark", None)
        configs.append(proxy)
        listeners.append({"name": f"test-{i}", "type": "http", "listen": "127.0.0.1",
                          "port": port, "proxy": alias,
                          "users": [{"username": "probe", "password": token}]})
    names = {n["server"] for n in nodes.values()}
    # Static hosts are consulted ahead of OS DNS by the isolated core.
    # Numeric IPs can be used directly and need no hosts entry.
    host_map = {h: addresses[h] for h in names if str(h) != addresses[h]}
    cfg = {"mode": "rule", "log-level": "silent",
           "allow-lan": False, "hosts": host_map, "ipv6": any(":" in addresses[h] for h in names),
           "tun": {"enable": False}, "dns": {"enable": False, "use-hosts": True},
           "proxies": configs, "listeners": listeners, "rules": ["MATCH,REJECT"]}
    if interface:
        cfg["interface-name"] = interface
    return cfg


@contextlib.contextmanager
def _listeners(nodes, addresses, interface, binary, *, cancelled=None):
    # The private temporary directory holds only core cache files. The actual
    # proxy definitions and per-scan listener password are kept in an anonymous fd.
    with contextlib.ExitStack() as stack:
        directory = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="ferry-", ignore_cleanup_errors=platform_ops.IS_WINDOWS)
        )
        ports = {}
        token = secrets.token_hex(14)
        is_singbox = Path(binary).stem == "sing-box"
        pass_fds = ()
        with contextlib.ExitStack() as reservations:
            for name in nodes:
                handle = reservations.enter_context(socket.socket())
                handle.bind(("127.0.0.1", 0))
                port = handle.getsockname()[1]
                ports[name] = port
            if hasattr(os, "memfd_create") and not platform_ops.IS_WINDOWS:
                fd = os.memfd_create("ferry-config", os.MFD_CLOEXEC)
                output = stack.enter_context(os.fdopen(fd, "w+", encoding="utf-8"))
                if is_singbox:
                    config = singbox.probes(nodes, addresses, ports, token, interface)
                    json.dump(config, output)
                    args = [binary, "run", "-D", directory, "-c", f"/proc/self/fd/{fd}"]
                else:
                    config = _mihomo_probes(nodes, addresses, ports, token, interface)
                    yaml.safe_dump(config, output, allow_unicode=True)
                    args = [binary, "-d", directory, "-f", f"/proc/self/fd/{fd}"]
                output.flush()
                output.seek(0)
                pass_fds = (fd,)
            else:
                cfg_path = Path(directory) / ("config.json" if is_singbox else "config.yaml")
                with cfg_path.open("w", encoding="utf-8") as output:
                    if is_singbox:
                        json.dump(singbox.probes(nodes, addresses, ports, token, interface), output)
                        args = [binary, "run", "-D", directory, "-c", str(cfg_path)]
                    else:
                        yaml.safe_dump(_mihomo_probes(nodes, addresses, ports, token, interface), output, allow_unicode=True)
                        args = [binary, "-d", directory, "-f", str(cfg_path)]
        popen_extra = dict(platform_ops.popen_kwargs())
        if pass_fds:
            popen_extra["pass_fds"] = pass_fds
        proc = subprocess.Popen(args,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **popen_extra)
        def stop():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        stack.callback(stop)
        pending = set(ports.values())
        deadline = time.monotonic() + 5
        while pending:
            if cancelled and cancelled():
                raise ScanCancelled()
            if proc.poll() is not None:
                raise _CoreRejected()
            if time.monotonic() >= deadline:
                raise _CoreRejected()
            for port in list(pending):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=.1).close()
                    pending.remove(port)
                except OSError:
                    pass
            if pending:
                time.sleep(.04)
        yield ports, token, proc.pid


def _socket_snapshot(ss, pid, address, port):
    """Obtain two TCP_INFO byte counters per inode; missing access is unknown."""
    dst = f"[{address}]" if ":" in address else address
    try:
        cmd = [ss, "-Htinep", "state", "established", "dst", dst,
               "and", "dport", "=", str(port)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=.8)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    lines = result.stdout.splitlines()
    sockets = {}
    for i, row in enumerate(lines[:-1]):
        if f"pid={pid}," not in row:
            continue
        inode = re.search(r"\bino:(\d+)", row)
        stats = lines[i + 1]
        sent = re.search(r"\bbytes_sent:(\d+)", stats)
        if inode and sent:
            retr = re.search(r"\bbytes_retrans:(\d+)", stats)
            # iproute2 omits the retrans field when it equals zero.
            sockets[inode[1]] = (int(sent[1]), int(retr[1]) if retr else 0)
    return sockets


@contextlib.contextmanager
def _transport_sample(ss, pid, address, port):
    """Sample only real TCP relay sockets opened by this isolated candidate.

    Short-lived sockets can close between samples. Totals are observed bytes,
    not on-wire loss or an application-specific retransmission rate.
    """
    totals = {}
    baseline = _socket_snapshot(ss, pid, address, port) if ss else None
    if baseline is None:
        yield totals
        return
    end = threading.Event()
    latest = {}

    def observe():
        snapshot = _socket_snapshot(ss, pid, address, port)
        if snapshot is not None:
            latest.update(snapshot)

    def poll():
        while not end.wait(.10):
            observe()

    worker = threading.Thread(target=poll, daemon=True)
    worker.start()
    try:
        yield totals
    finally:
        end.set()
        worker.join()
        observe()
        sent = retrans = flows = 0
        for inode, (size, retries) in latest.items():
            old_size, old_retries = baseline.get(inode, (0, 0))
            if size > old_size:
                flows += 1
                sent += size - old_size
                retrans += max(0, retries - old_retries)
        if flows and sent >= retrans:
            totals.update(sent=sent, retrans=retrans, flows=flows)


def _result(error, seconds=0.0, status=0):
    return {"ok": not error, "seconds": round(seconds, 4), "status": status, "error": error}


_HTTP_STATUS_RE = re.compile(rb"^HTTP/\d(?:\.\d)?\s+(\d{3})(?:[ \t]+([^\r\n]*))?", re.I)


def _parse_http_stream(buf):
    """Parse final HTTP status, Content-Type, and body offset from curl -i output."""
    pos = 0
    while True:
        sep_idx = buf.find(b"\r\n\r\n", pos)
        sep_len = 4
        lf_idx = buf.find(b"\n\n", pos)
        if lf_idx != -1 and (sep_idx == -1 or lf_idx < sep_idx):
            sep_idx = lf_idx
            sep_len = 2
        if sep_idx == -1:
            return None
        header_block = buf[pos:sep_idx]
        next_pos = sep_idx + sep_len
        lines = header_block.splitlines()
        if not lines:
            return None
        match = _HTTP_STATUS_RE.match(lines[0].strip())
        if not match:
            return None
        code = int(match.group(1))
        reason = (match.group(2) or b"").strip().lower()
        if (100 <= code < 200) or (code == 200 and b"connection established" in reason):
            pos = next_pos
            continue
        if buf[next_pos:next_pos + 5].upper() == b"HTTP/" and _HTTP_STATUS_RE.match(buf[next_pos:next_pos + 32]):
            pos = next_pos
            continue
        ctype = ""
        for raw_line in lines[1:]:
            if b":" not in raw_line:
                continue
            name, _, val = raw_line.partition(b":")
            if name.strip().lower() == b"content-type":
                ctype = val.strip().decode("ascii", errors="replace")
        return code, ctype, next_pos


def _curl_error(returncode):
    return {28: "timeout", 35: "tls", 56: "receive", 60: "certificate",
            7: "connect", 52: "empty-reply"}.get(returncode, f"curl-{returncode}")


def _request_capped(args, url, credentials, endpoint, timeout, started, *, cancel_event=None, proc_lock=None, active_procs=None):
    proc = subprocess.Popen([*args, url], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            **platform_ops.popen_kwargs())
    if cancel_event is not None and proc_lock is not None and active_procs is not None:
        with proc_lock:
            active_procs.add(proc)
            aborted = cancel_event.is_set()
        if aborted:
            try:
                proc.kill()
            except OSError:
                pass
    timed_out = threading.Event()

    def on_timeout():
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    watchdog = threading.Timer(timeout + 2, on_timeout)
    watchdog.daemon = True
    watchdog.start()
    buf = bytearray()
    parsed = None
    truncated = False
    header_limit = 65536
    try:
        try:
            if credentials:
                proc.stdin.write(credentials)
            proc.stdin.close()
        except OSError:
            pass
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if parsed is None:
                parsed = _parse_http_stream(buf)
                if parsed is None and len(buf) > header_limit:
                    truncated = True
                    break
            if parsed is not None and len(buf) - parsed[2] >= endpoint.max_bytes:
                truncated = True
                break
        try:
            proc.stdout.close()
        except OSError:
            pass
        if truncated and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            returncode = proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            returncode = proc.wait()
    except OSError:
        if cancel_event is not None and cancel_event.is_set():
            raise ScanCancelled()
        return _result("connect", time.monotonic() - started)
    finally:
        watchdog.cancel()
        if cancel_event is not None and proc_lock is not None and active_procs is not None:
            with proc_lock:
                active_procs.discard(proc)
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
    seconds = time.monotonic() - started
    if cancel_event is not None and cancel_event.is_set():
        raise ScanCancelled()
    if timed_out.is_set():
        return _result("timeout", seconds)
    if parsed is None:
        parsed = _parse_http_stream(buf)
    if parsed is None:
        if returncode:
            return _result(_curl_error(returncode), seconds)
        return _result("invalid-curl-output", seconds)
    code, ctype, body_offset = parsed
    if returncode and not truncated:
        err = _curl_error(returncode)
    else:
        body = bytes(buf[body_offset:body_offset + endpoint.max_bytes])
        err = validate(endpoint, code, ctype, body)
    return _result(err, seconds, code)


def _request(curl, port, token, endpoint, timeout, *, cancel_event=None, proc_lock=None, active_procs=None):
    if cancel_event is not None and cancel_event.is_set():
        raise ScanCancelled()
    args = [curl, "-q", "--silent", "--show-error"]
    if not platform_ops.IS_WINDOWS:
        # Windows' built-in Schannel curl.exe is compiled without HTTP/2 support.
        args.append("--http2")
    capped = getattr(endpoint, "max_bytes", 0) > 0
    args += ["--compressed",
             "--noproxy", "", "--proxy", f"http://127.0.0.1:{port}", "--config", "-",
             "--connect-timeout", str(min(timeout, 5)), "--max-time", str(timeout),
             "-H", "Accept-Language: en-US,en;q=0.9"]
    args += ["-i"] if capped else ["-w", "\n%{http_code}\t%{time_total}\t%{content_type}"]
    for header in endpoint.headers:
        args += ["-H", header]
    if endpoint.post:
        args += ["-H", "Content-Type: application/json", "--data", "{}"]
    started = time.monotonic()
    credentials = f'proxy-user = "probe:{token}"\n'.encode() if token else b""
    if capped:
        return _request_capped(
            args, endpoint.url, credentials, endpoint, timeout, started,
            cancel_event=cancel_event, proc_lock=proc_lock, active_procs=active_procs,
        )
    if cancel_event is None or proc_lock is None or active_procs is None:
        try:
            run = subprocess.run([*args, endpoint.url], input=credentials,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout + 2,
                                 **platform_ops.popen_kwargs())
            stdout, returncode = run.stdout, run.returncode
        except subprocess.TimeoutExpired:
            return _result("timeout", time.monotonic() - started)
    else:
        proc = subprocess.Popen([*args, endpoint.url], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                **platform_ops.popen_kwargs())
        with proc_lock:
            active_procs.add(proc)
            aborted = cancel_event.is_set()
        if aborted:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            try:
                stdout, _ = proc.communicate(input=credentials, timeout=timeout + 2)
                returncode = proc.returncode
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                if cancel_event.is_set():
                    raise ScanCancelled()
                return _result("timeout", time.monotonic() - started)
            except OSError:
                if cancel_event.is_set():
                    raise ScanCancelled()
                return _result("connect", time.monotonic() - started)
        finally:
            with proc_lock:
                active_procs.discard(proc)
        if cancel_event.is_set():
            raise ScanCancelled()
    body, _, info = stdout.rpartition(b"\n")
    try:
        code_text, elapsed, ctype = info.split(b"\t", 2)
        code = int(code_text)
        seconds = float(elapsed)
    except ValueError:
        return _result("invalid-curl-output", time.monotonic() - started)
    if returncode:
        err = _curl_error(returncode)
    else:
        err = validate(endpoint, code, ctype.decode("ascii", errors="replace"), body)
    return _result(err, seconds, code)


def _batches(nodes, addresses, interface, binary, run, reject, *, cancelled=None):
    if not nodes:
        return
    if cancelled and cancelled():
        raise ScanCancelled()
    try:
        listener_ctx = (
            _listeners(nodes, addresses, interface, binary, cancelled=cancelled)
            if cancelled is not None
            else _listeners(nodes, addresses, interface, binary)
        )
        with listener_ctx as (ports, token, pid):
            run({n: (port, token, pid) for n, port in ports.items()})
    except (_CoreRejected, singbox.Unsupported) as err:
        if len(nodes) == 1:
            reason = "unsupported-node-config" if isinstance(err, singbox.Unsupported) else "invalid-node-config"
            reject(next(iter(nodes)), reason)
        else:
            items = list(nodes.items())
            split = len(items) // 2
            for subset in (items[:split], items[split:]):
                _batches(dict(subset), addresses, interface, binary, run, reject, cancelled=cancelled)


def inspect_routes(nodes, *, resolve, interface, check, record, workers=2, engine="mihomo"):
    """Run independent, read-only diagnostics through each selected route."""
    binary = core_runtime.binary(engine)
    valid, invalid, addresses = _prepare(nodes,resolve,workers)

    def reject(name, reason):
        record(name, {"status":"unavailable","checked":time.time(),"summary":"独立线路未能建立",
                      "items":[],"note":reason})

    def batch(listeners):
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            futures = {pool.submit(check, name, port, token):name for name,(port,token,_) in listeners.items()}
            for future in concurrent.futures.as_completed(futures):
                name = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    reject(name,type(exc).__name__)
                else:
                    record(name,result)
        finally:
            pool.shutdown(wait=True,cancel_futures=True)

    for name,why in invalid.items():
        reject(name,why)
    _batches(valid,addresses,interface,binary,batch,reject)


def measure(nodes, *, socket_path=None, resolve=None, workers=4, timeout=8, rounds=1,
            interface=None, on_result=None, transport=False, preset=DEFAULT_PRESET, engine="mihomo",
            locate=(), priority=None, cancelled=None):
    """Return one record per node and round, invoking on_result in the calling thread.

    nodes is a name→Mihomo proxy mapping or a list of proxy definitions. resolve
    takes a server hostname and returns a real IP. Alternatively pass socket_path
    to the production Mihomo controller. Existing selectors are never touched.
    transport=True allocates an isolated PID for each of up to five finalists.
    Its per-round transport field is None when no TCP bytes could be sampled.
    """
    if preset not in PRESETS:
        raise ValueError("未知检测目标")
    endpoints = PRESETS[preset].endpoints
    if not 1 <= workers <= 32 or not 1 <= timeout <= 120 or not 1 <= rounds <= 100:
        raise ValueError("无效的探测并发数、超时或轮数")
    if not isinstance(nodes, Mapping):
        nodes = {n["name"]: n for n in nodes}
    if not nodes:
        return []
    if transport and len(nodes) > 5:
        raise ValueError("TCP 重传复核最多同时比较 5 条候选线路")
    curl = (shutil.which("curl.exe") or shutil.which("curl")) if platform_ops.IS_WINDOWS else shutil.which("curl")
    core = core_runtime.binary(engine)
    if not curl:
        raise RuntimeError("线路检测需要 curl")
    iface = interface or _uplink()
    if not platform_ops.IS_WINDOWS:
        socket.if_nametoindex(iface)
    if resolve is None:
        if not socket_path:
            raise ValueError("必须提供 resolve 或 socket_path")
        def resolve(h):
            return _resolve_api(socket_path, h)
    if cancelled and cancelled():
        raise ScanCancelled()
    valid, invalid, addresses = _prepare(nodes, resolve, workers, cancelled=cancelled)
    out = []
    def emit(row):
        row["preset"] = preset
        out.append(row)
        if on_result:
            on_result(row)

    def emit_failure(name, reason):
        for i in range(1, rounds + 1):
            row = {"node": name, "round": i, "gemini": _result(reason),
                   "antigravity": _result(reason)}
            if transport:
                row["transport"] = None
            emit(row)

    for name, reason in invalid.items():
        emit_failure(name, reason)

    ss = shutil.which("ss") if (transport and not platform_ops.IS_WINDOWS) else None

    def sample_rounds(listeners):
        cancel_event = threading.Event()
        proc_lock = threading.Lock()
        active_procs = set()

        def abort_active():
            cancel_event.set()
            with proc_lock:
                procs = list(active_procs)
            for p in procs:
                try:
                    p.kill()
                except OSError:
                    pass

        def sample(name, i):
            if cancel_event.is_set():
                raise ScanCancelled()
            port, token, pid = listeners[name]
            node = valid[name]
            monitor = (_transport_sample(ss, pid, addresses[node["server"]], node.get("port"))
                       if transport and node.get("port") else contextlib.nullcontext({}))
            row = {"node": name, "round": i}
            with monitor as totals:
                # These two storage slots are shared by the independent per-preset histories.
                for slot, endpoint in zip(("gemini", "antigravity"), endpoints):
                    row[slot] = _request(
                        curl, port, token, endpoint, timeout,
                        cancel_event=cancel_event if cancelled else None,
                        proc_lock=proc_lock if cancelled else None,
                        active_procs=active_procs if cancelled else None,
                    )
            if transport:
                row["transport"] = totals or None
            if i == 1 and name in locate:
                if cancel_event.is_set():
                    raise ScanCancelled()
                from coffee_check import exit_country
                row["country"] = exit_country(port, token)
            return row

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            for i in range(1, rounds + 1):
                if cancelled and cancelled():
                    abort_active()
                    raise ScanCancelled()
                order = list(listeners)
                random.shuffle(order)
                if priority:
                    # Keep the random order within each priority tier.
                    order.sort(key=lambda name: priority.get(name, 2))
                pending = {pool.submit(sample, n, i) for n in order}
                while pending:
                    if cancelled and cancelled():
                        abort_active()
                        for task in pending:
                            task.cancel()
                        raise ScanCancelled()
                    done, pending = concurrent.futures.wait(
                        pending, timeout=0.15 if cancelled else None,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for task in done:
                        emit(task.result())
        except BaseException:
            abort_active()
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    if transport:
        with contextlib.ExitStack() as stack:
            listeners = {}
            for n, config in valid.items():
                if cancelled and cancelled():
                    raise ScanCancelled()
                try:
                    ports, token, pid = stack.enter_context(
                        _listeners({n: config}, addresses, iface, core, cancelled=cancelled)
                    )
                    listeners[n] = (ports[n], token, pid)
                except (_CoreRejected, singbox.Unsupported) as err:
                    reason = "unsupported-node-config" if isinstance(err, singbox.Unsupported) else "invalid-node-config"
                    emit_failure(n, reason)
            sample_rounds(listeners)
    else:
        _batches(valid, addresses, iface, core, sample_rounds, emit_failure, cancelled=cancelled)
    return out
