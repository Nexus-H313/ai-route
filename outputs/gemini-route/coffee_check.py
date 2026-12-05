"""Public network diagnostics used by the Net.Coffee Claude page.

Raw trace addresses are used only to compare exits in memory. Results expose
country codes, IP families, elapsed times and source status. The site performs
its reputation, DNS and WebRTC tests in the interactive page.
"""
import ipaddress
import json
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit


TRACE_HOSTS = ("claude.ai", "www.anthropic.com", "1.1.1.1")
STATUS_URL = "https://ip.net.coffee/claude/status.json"
INDICATORS = {"none": "正常", "minor": "轻微故障", "major": "重大故障",
              "critical": "严重故障", "maintenance": "维护"}
_status_cache = None
_status_lock = threading.Lock()
_cooldowns = {}
_cooldown_lock = threading.Lock()


def _retry_seconds(value):
    try:
        return max(1, int(value))
    except (ValueError, TypeError):
        try:
            return max(1, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
        except (ValueError, TypeError, OverflowError):
            return 300


def _cooldown_file(host):
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "gemini-route" / "netcoffee-cooldowns" / host


def _backoff(host, delay=None):
    """Keep a server-requested delay across timer runs, storing only its deadline."""
    with _cooldown_lock:
        path = _cooldown_file(host)
        current = _cooldowns.get(host, 0)
        try:
            current = max(current, float(path.read_text()))
        except (OSError, ValueError):
            pass
        if delay is not None:
            current = max(current, time.time() + delay)
            try:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
                    f.write(str(current))
                os.replace(f.name, path)
            except OSError:
                pass
        _cooldowns[host] = current
        return current > time.time()


def _get(port, token, url, deadline):
    """GET via the candidate's local listener. Do not forward response text to logs."""
    host = urlsplit(url).hostname
    if _backoff(host):
        return None, 0, "限流冷却中"
    seconds = min(4.0, deadline - time.monotonic())
    if seconds <= 0:
        return None, 0, "本轮超时"
    args = ["curl", "-q", "--silent", "--compressed", "--include", "--suppress-connect-headers",
            "--max-filesize", "131072", "--noproxy", "", "--proxy", f"http://127.0.0.1:{port}",
            "--config", "-", "--connect-timeout", str(seconds), "--max-time", str(seconds), url]
    auth = f'proxy-user = "probe:{token}"\n'.encode() if token else b""
    started = time.monotonic()
    try:
        p = subprocess.run(args, input=auth, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=seconds + .5)
    except (OSError, subprocess.SubprocessError):
        return None, 0, "请求未完成"
    elapsed = round(1000 * (time.monotonic() - started))
    raw = p.stdout
    # curl --include can contain interim 1xx responses before the final headers.
    while True:
        header, separator, raw = raw.partition(b"\r\n\r\n")
        lines = header.split(b"\r\n")
        status = re.match(rb"HTTP/[\d.]+\s+(\d{3})\b", lines[0])
        if not separator or not status:
            return None, elapsed, "超时" if p.returncode == 28 else "无有效 HTTP 响应"
        code = int(status[1])
        if not 100 <= code < 200:
            break
    if code in (429, 503):
        fields = {k.strip().lower(): v.strip() for l in lines[1:] for k,_,v in [l.partition(b":")]}
        if code == 429 or b"retry-after" in fields:
            delay = _retry_seconds(fields.get(b"retry-after", b"").decode("ascii", errors="ignore"))
            _backoff(host, delay)
            return None, elapsed, f"HTTP {code}（限流）"
    if code != 200:
        return None, elapsed, f"HTTP {code}"
    if p.returncode:
        return None, elapsed, "超时" if p.returncode == 28 else "响应不完整"
    return raw, elapsed, ""


def _parse_trace(body, host):
    if not body or len(body) > 8192:
        return None
    fields = dict(l.split("=", 1) for l in body.decode("ascii", errors="replace").splitlines()
                  if "=" in l)
    if fields.get("h", "").lower() != host:
        return None
    try:
        addr = ipaddress.ip_address(fields["ip"])
    except (KeyError, ValueError):
        return None
    country = fields.get("loc", "")
    if not re.fullmatch("[A-Z]{2}", country) or country == "XX":
        country = None
    return addr, country


def exit_country(port, token):
    host = "1.1.1.1"
    body, _, _ = _get(port, token, f"https://{host}/cdn-cgi/trace", time.monotonic() + 3)
    trace = _parse_trace(body, host)
    return trace[1] if trace else None


def _site_status(port, token, deadline):
    global _status_cache
    if not _status_lock.acquire(timeout=max(0, deadline - time.monotonic())):
        return None, "状态数据等待超时"
    try:
        if _status_cache and _status_cache[0] > time.monotonic():
            return _status_cache[1:]
        body, _, error = _get(port, token, STATUS_URL, deadline)
        status = None
        if body:
            try:
                doc = json.loads(body)
                if isinstance(doc, dict) and isinstance(doc.get("overall_indicator"), str):
                    status = INDICATORS.get(doc["overall_indicator"])
            except (ValueError, TypeError, UnicodeError):
                pass
        if not status and not error:
            error = "服务状态数据格式未识别"
        # The status feed is global. Cache successes for 15 minutes, and suppress
        # retries for 30s on failures so a full scan does not hammer the source.
        _status_cache = (time.monotonic() + (900 if status else 30), status, error)
        return status, error
    finally:
        _status_lock.release()


def check(port, token, timeout=12):
    """Return public exit/availability fields; addresses and raw responses stay local."""
    deadline = time.monotonic() + timeout
    checked = time.time()
    items = []
    traces = {}
    errors = []
    for host in TRACE_HOSTS:
        body, elapsed, error = _get(port, token, f"https://{host}/cdn-cgi/trace", deadline)
        parsed = _parse_trace(body, host)
        if parsed:
            traces[host] = parsed
            addr, country = parsed
            value = f"{country or '地区未知'} · IPv{addr.version} · {elapsed} ms"
        else:
            error = error or "响应并非预期 trace"
            errors.append(error)
            value = "未取得（" + error + "）"
        label = "Cloudflare 对照出口" if host == "1.1.1.1" else host + " 出口"
        items.append({"label": label, "value": value})
    claude = traces.get("claude.ai")
    cf = traces.get("1.1.1.1")
    if claude and cf:
        same = "相同" if claude[0] == cf[0] else "不同"
        items.append({"label": "Claude 与 Cloudflare 报告的出口地址", "value": same})
    status, status_error = _site_status(port, token, deadline)
    items.append({"label": "Claude 服务状态（各线路共享）",
                  "value": status or "未取得（" + status_error + "）"})
    if status_error:
        errors.append(status_error)
    if len(traces) == 3 and status:
        level = "ok"
    elif traces:
        level = "partial"
    else:
        level = "rate-limited" if any("限流" in msg for msg in errors) else "unavailable"
    summary = f"网络出口实测 {len(traces)}/3"
    if claude and claude[1]:
        summary += f"，Claude 出口 {claude[1]}"
    return {"source": "Net.Coffee", "status": level, "checked": checked, "summary": summary,
            "items": items, "note": "分别测量三个目标的出口地区、地址族与响应时间。"}
