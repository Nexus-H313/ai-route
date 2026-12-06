"""Read CZGPT's own published test in a fresh local Chromium profile."""
import base64
import contextlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time

import platform_ops


CZGPT = "https://www.czgptai.com/claude-env-check"
COFFEE = "https://ip.net.coffee/claude/"
NOTE = "测量本机临时浏览器的时区、语言、字体和区域设置。日常浏览器的设置可能不同。"


class PageError(RuntimeError):
    pass


class PrivateBrowser:
    """Chrome's DevTools pipe is private to this process and its child."""
    def __init__(self, process, proxy=None):
        self.process = process
        self.buffer = b""
        self.request_id = 0
        self.session = None
        self.proxy = proxy
        self.authenticated = False
        self.challenged_requests = set()
        self.readable = selectors.DefaultSelector()
        self.readable.register(process.stdout, selectors.EVENT_READ)

    def _send(self, method, params=None, attached=True):
        self.request_id += 1
        request = {"id":self.request_id, "method":method, "params":params or {}}
        if attached and self.session:
            request["sessionId"] = self.session
        self.process.stdin.write(json.dumps(request).encode() + b"\0")
        self.process.stdin.flush()
        return request["id"]

    def _network_event(self, message):
        if not self.proxy or message.get("sessionId") != self.session:
            return
        event = message.get("method")
        p = message.get("params", {})
        if event == "Fetch.requestPaused":
            self._send("Fetch.continueRequest", {"requestId":p["requestId"]})
        if event == "Fetch.authRequired":
            port, token = self.proxy
            challenge = p.get("authChallenge", {})
            response = {"response":"CancelAuth"}
            if (challenge.get("source") == "Proxy"
                    and challenge.get("origin") == f"http://127.0.0.1:{port}"
                    and p["requestId"] not in self.challenged_requests):
                self.challenged_requests.add(p["requestId"])
                response = {"response":"ProvideCredentials","username":"probe","password":token}
                self.authenticated = True
            self._send("Fetch.continueWithAuth", {"requestId":p["requestId"],"authChallengeResponse":response})

    def command(self, method, params=None, timeout=5, attached=True):
        call = self._send(method, params, attached)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if b"\0" not in self.buffer:
                if not self.readable.select(max(0, deadline-time.monotonic())):
                    break
                chunk = os.read(self.process.stdout.fileno(), 65536)
                if not chunk:
                    raise PageError("浏览器提前退出")
                self.buffer += chunk
            if b"\0" in self.buffer:
                raw, self.buffer = self.buffer.split(b"\0", 1)
                response = json.loads(raw)
                if response.get("id") == call:
                    if "error" in response:
                        raise PageError("浏览器未能执行页面操作")
                    return response.get("result", {})
                self._network_event(response)
        raise PageError("浏览器响应超时")

    def navigate(self, url):
        if self.session is None:
            page = self.command("Target.createTarget", {"url":"about:blank"})
            attached = self.command("Target.attachToTarget", {"targetId":page["targetId"], "flatten":True})
            self.session = attached["sessionId"]
            if self.proxy:
                self.command("Fetch.enable", {"handleAuthRequests":True})
        result = self.command("Page.navigate", {"url":url}, timeout=10)
        if result.get("errorText"):
            raise PageError("环境检测连接失败")

    def evaluate(self, expression):
        result = self.command("Runtime.evaluate", {"expression":expression, "returnByValue":True})
        if "exceptionDetails" in result:
            raise PageError("未能读取浏览器检测项")
        return result.get("result",{}).get("value")


class _CdpWebSocket:
    """Minimal stdlib RFC 6455 loopback WebSocket client for Windows Chrome/Edge CDP."""

    def __init__(self, port, path, timeout=5.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(req)
        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in self.buf:
            self._fill(deadline)
        sep = self.buf.index(b"\r\n\r\n")
        head = bytes(self.buf[:sep])
        del self.buf[:sep + 4]
        if not head.startswith(b"HTTP/1.1 101"):
            self.close()
            raise PageError("浏览器调试连接握手失败")

    def _fill(self, deadline):
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("websocket timeout")
        self.sock.settimeout(rem)
        chunk = self.sock.recv(65536)
        if not chunk:
            raise PageError("浏览器提前退出")
        self.buf.extend(chunk)

    def _read_exact(self, n, deadline):
        while len(self.buf) < n:
            self._fill(deadline)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def _send_frame(self, opcode, payload):
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv_text(self, deadline):
        fragments = []
        while True:
            b1, b2 = self._read_exact(2, deadline)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            mask = self._read_exact(4, deadline) if masked else None
            data = self._read_exact(length, deadline)
            if mask is not None:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:
                raise PageError("浏览器提前退出")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            fragments.append(data)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class _WinPrivateBrowser(PrivateBrowser):
    """Windows Chrome/Edge CDP client over loopback WebSocket."""

    def __init__(self, process, ws, proxy=None):
        self.process = process
        self.ws = ws
        self.request_id = 0
        self.session = None
        self.proxy = proxy
        self.authenticated = False
        self.challenged_requests = set()

    def _send(self, method, params=None, attached=True):
        self.request_id += 1
        request = {"id": self.request_id, "method": method, "params": params or {}}
        if attached and self.session:
            request["sessionId"] = self.session
        self.ws.send_text(json.dumps(request))
        return request["id"]

    def command(self, method, params=None, timeout=5, attached=True):
        call = self._send(method, params, attached)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                raw = self.ws.recv_text(deadline)
            except (TimeoutError, socket.timeout):
                break
            response = json.loads(raw)
            if response.get("id") == call:
                if "error" in response:
                    raise PageError("浏览器未能执行页面操作")
                return response.get("result", {})
            self._network_event(response)
        raise PageError("浏览器响应超时")


def _win_browser_binary():
    for name in ("chrome.exe", "msedge.exe", "chromium.exe", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    roots = [os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")]
    rels = (
        r"Google\Chrome\Application\chrome.exe",
        r"Microsoft\Edge\Application\msedge.exe",
        r"Chromium\Application\chrome.exe",
    )
    for root in roots:
        if not root:
            continue
        for rel in rels:
            candidate = Path(root) / rel
            if candidate.is_file():
                return str(candidate)
    return None


@contextlib.contextmanager
def _win_browser(proxy=None):
    binary = _win_browser_binary()
    if not binary:
        raise PageError("未安装 Chrome 或 Edge 浏览器")
    with tempfile.TemporaryDirectory(prefix="ferry-browser-", ignore_cleanup_errors=True) as directory:
        args = [
            binary, "--remote-debugging-port=0", "--headless=new",
            "--user-data-dir=" + directory, "--no-first-run",
            "--no-default-browser-check", "--disable-gpu",
        ]
        if proxy:
            port, token = proxy
            if type(port) is not int or not (1 <= port <= 65535) or not isinstance(token, str) or not token:
                raise PageError("本地代理参数无效")
            args.append(f"--proxy-server=http://127.0.0.1:{port}")
        args.append("about:blank")
        proc = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, **platform_ops.popen_kwargs(),
        )
        ws = None
        try:
            active_file = Path(directory) / "DevToolsActivePort"
            deadline = time.monotonic() + 8.0
            cdp_port = None
            ws_path = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise PageError("浏览器提前退出")
                try:
                    lines = active_file.read_text(encoding="utf-8").splitlines()
                    if len(lines) >= 2 and lines[0].strip().isdigit() and lines[1].strip().startswith("/"):
                        cdp_port = int(lines[0].strip())
                        ws_path = lines[1].strip()
                        break
                except OSError:
                    pass
                time.sleep(0.08)
            if cdp_port is None:
                raise PageError("临时浏览器调试接口启动超时")
            ws = _CdpWebSocket(cdp_port, ws_path, timeout=5.0)
            yield _WinPrivateBrowser(proc, ws, proxy)
        finally:
            if ws is not None:
                ws.close()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=4, **platform_ops.popen_kwargs(),
                    )
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass


@contextlib.contextmanager
def _browser(proxy=None):
    if platform_ops.IS_WINDOWS:
        with _win_browser(proxy) as page:
            yield page
        return
    binary = next((p for name in ("google-chrome","chromium","chromium-browser")
                   if (p := shutil.which(name))), None)
    if not binary:
        raise PageError("未安装 Chrome 或 Chromium")
    with tempfile.TemporaryDirectory(prefix="ferry-browser-") as directory:
        # On Linux Chromium reads debugging commands on fd 3 and replies on fd 4.
        # The shell only maps descriptors; path arguments are passed separately.
        args = ["/bin/sh","-c",'exec 3<&0 4>&1; exec </dev/null >/dev/null; exec "$@"',
                "ferry-browser", binary, "--remote-debugging-pipe","--headless",
                "--user-data-dir="+directory,"--no-first-run","--no-default-browser-check"]
        if proxy:
            port, token = proxy
            if type(port) is not int or not (1 <= port <= 65535) or not isinstance(token,str) or not token:
                raise PageError("本地代理参数无效")
            args.append(f"--proxy-server=http://127.0.0.1:{port}")
        args.append("about:blank")
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        page = PrivateBrowser(proc,proxy)
        try:
            yield page
        finally:
            page.readable.close()
            proc.stdin.close()
            proc.stdout.close()
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()


_CZ_SIGNALS = ("系统时区", "浏览器语言", "语言文字特征", "字体地区特征", "厂商字体异常",
               "浏览器地区特征", "设备地区特征", "Intl 区域设置", "时区偏移", "Emoji 渲染风格",
               "浏览器/应用环境", "设备/系统线索")

# Evaluation reads the published results from the rendered UI only. In
# particular, none of the site's JS state, cookies or storage is inspected.
_CZ_READ = r"""(() => {
  if (location.hostname !== 'www.czgptai.com' || !document.body) return {};
  const buttons = Array.from(document.querySelectorAll('button'));
  const start = buttons.find(b => b.innerText.trim() === '开始检测');
  const end = buttons.find(b => /^(重新|再次)检测$/.test(b.innerText.trim()));
  if (!end) return {start: !!start && !start.disabled && document.readyState === 'complete'};
  const panel = end.parentElement;
  const text = panel.innerText.split('\n').map(t => t.trim()).filter(Boolean);
  const score = text.find(t => /^\d{1,3}$/.test(t));
  const level = text.find(t => /((高|中|低)风险|高危|低危|安全环境|限制环境)/.test(t) && t.length < 26);
  const signals = Array.from(document.querySelectorAll('h4')).map(h => {
    const card = h.closest('.cursor-pointer');
    const flag = card && card.querySelector('div.shrink-0 span');
    return [h.innerText.trim(), flag ? flag.innerText.trim() : ''];
  });
  return {done:true,score:score ?? '',level:level ?? '', signals};
})()"""
_CZ_START = r"""(() => {
  const b = Array.from(document.querySelectorAll('button')).find(b => b.innerText.trim() === '开始检测');
  if (location.hostname === 'www.czgptai.com' && b && !b.disabled) { b.click(); return true; }
  return false;
})()"""

_NET_READ = r"""(() => {
  if (location.hostname !== 'ip.net.coffee' || !document.body) return {};
  const e = id => document.getElementById(id);
  if (!e('gaugeScore')) return {};
  const shown = id => (e(id)?.innerText || '').trim();
  const selected = (id, names) => {
    const result = {};
    for (const row of (e(id)?.querySelectorAll('.risk-row') || [])) {
      const label = row.querySelector('.risk-label')?.innerText.trim();
      const value = row.querySelector('.risk-value')?.innerText.trim();
      if (names.includes(label) && value) result[label] = value.trim().slice(0, 90);
    }
    return result;
  };
  // Compare exit addresses inside the document without returning the addresses.
  const addr = id => {
    const s = shown(id);
    if (/^(?:\d{1,3}\.){3}\d{1,3}$/.test(s) || /^[0-9a-f:]+:[0-9a-f:]+$/i.test(s)) return s;
  };
  const cf = addr('ipAddr'), ai = addr('ipAddrClaude');
  const scoreText = shown('gaugeScore');
  const scoreMatch = scoreText.match(/^(\d{1,3})(?:\s|$|\/)/);
  const device = selected('deviceContent',['时区','语言','触屏','网络类型','Do Not Track',
                                            'WebGL 渲染器','Canvas 指纹']);
  for (const field of ['WebGL 渲染器','Canvas 指纹']) {
    if (device[field]) device[field] = /未知|不可用|不支持|禁用|失败|^[-—]+$/.test(device[field])
      ? '未能读取' : '已检出（仅记录可用性）';
  }
  return {
    score:scoreMatch ? Number(scoreMatch[1]) : null, support:shown('claudeRegionSupport'),
    egress:cf && ai ? (cf === ai ? '一致' : '不同') : '',
    props:selected('propsContent',['地区','城市','IP 属性','ASN','运营商']),
    device,
    flags:selected('securityContent',['VPN','代理 (Proxy)','Tor','机器人 (Crawler)','滥用记录']),
    service:selected('claudeAvailContent',['claude.ai','anthropic.com']),
    dns:selected('dnsLeakContent',['状态'])['状态'] || '',
    udp:selected('udpLeakContent',['状态'])['状态'] || ''
  };
})()"""


def _result(status, summary, items, note):
    return {"status":status, "checked":time.time(), "summary":summary, "items":items, "note":note}


def _shell_error(page):
    return page.evaluate(r"""(() => {
      if (!document.body) return '';
      const t = document.title.toLowerCase();
      if (/just a moment|verify you are human|attention required|security verification|安全验证/.test(t))
        return '检测遇到人工验证';
      if (/too many requests|^429\b/.test(t)) return '检测请求受到限流';
      if (/access denied|^403\b|^404\b|^5\d\d\b/.test(t)) return '未取得检测结果';
      return '';
    })()""")


def _run(url, read, note, timeout, proxy=None):
    try:
        deadline = time.monotonic() + timeout
        with _browser(proxy) as page:
            page.navigate(url)
            result = read(page, deadline)
            if proxy:
                if not page.authenticated:
                    raise PageError("指定的隔离线路未能确认")
                result["note"] = note
            return result
    except PageError as exc:
        msg = str(exc)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        msg = "无法启动临时浏览器或读取环境检测结果"
    return _result("unavailable", msg, [], note)


def _read_czgpt(page, deadline):
    attempts = 0
    next_click = 0
    while time.monotonic() < deadline:
        data = page.evaluate(_CZ_READ) or {}
        if data.get("done"):
            states = dict(data["signals"])
            items = []
            for label in _CZ_SIGNALS:
                value = states.get(label,"")
                # The collapsed result is a status or a count of suggestions,
                # not the site's raw device value or its remediation advice.
                if value and value not in ("待检测","检测中") and len(value) <= 24:
                    items.append({"label":label, "value":value})
            raw_score = data.get("score","")
            score = int(raw_score) if raw_score.isdigit() else -1
            level = data.get("level","")
            if 0 <= score <= 100 and level and items:
                status = "ok" if len(items) == len(_CZ_SIGNALS) else "partial"
                return dict(_result(status, f"环境风险参考分 {score}/100 · {level}", items, NOTE), score=score)
        elif data.get("start") and attempts < 2 and time.monotonic() >= next_click:
            # A server-rendered button may be visible before it is interactive.
            page.evaluate(_CZ_START)
            attempts += 1
            next_click = time.monotonic() + 4
        error = _shell_error(page)
        if error:
            raise PageError(error)
        time.sleep(.5)
    raise PageError("浏览器环境检测超时，未取得完整评分与分项结果")


def check(timeout=35):
    return _run(CZGPT, _read_czgpt, NOTE, timeout)


_NET_NOTE = "使用本机临时浏览器的桌面默认网络。DNS 和 WebRTC 的出口受浏览器代理和 Clash 分流规则影响。"


def _net_report(data):
    values = dict(data.get("props",{}), **data.get("flags",{}), **data.get("service",{}))
    values.update(data.get("device",{}))
    values.update({"Claude 支持地区":data.get("support"), "DNS 泄露检测":data.get("dns"),
                   "WebRTC UDP 泄露检测":data.get("udp"), "Cloudflare 与 Claude 出口":data.get("egress")})
    items = []
    for label, raw in values.items():
        if not isinstance(raw,str):
            continue
        value = " ".join(raw.split())[:80]
        if not value or value in ("-","--","—","未知","检测中","检测中...","正在检测","待检测"):
            continue
        if re.search(r"(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]*:[0-9a-f]*:[0-9a-f:]+", value, re.I):
            continue
        items.append({"label":label,"value":value})
    observed = {item["label"] for item in items if not any(
        part in item["value"] for part in ("失败","无法","超时","不支持检测","不可用","未知","检测中","正在检测"))}
    score = data.get("score")
    has_network_data = bool(observed.intersection({"地区","IP 属性","ASN","VPN","代理 (Proxy)","Tor","滥用记录"}))
    has_score = has_network_data and type(score) is int and 0 <= score <= 100
    summary = f"出口信任参考分 {score}/100" if has_score else "未取得出口信任参考分"
    required = {"地区", "IP 属性", "ASN", "Claude 支持地区", "VPN", "代理 (Proxy)", "Tor",
                "机器人 (Crawler)", "滥用记录", "claude.ai", "anthropic.com", "DNS 泄露检测", "WebRTC UDP 泄露检测"}
    status = "ok" if has_score and required <= observed else ("partial" if items or has_score else "unavailable")
    report = _result(status, summary, items, _NET_NOTE)
    if has_score:
        report["score"] = score
    return report


def _read_network(page, deadline):
    last = {}
    while time.monotonic() < deadline:
        last = page.evaluate(_NET_READ) or {}
        result = _net_report(last)
        if result["status"] == "ok":
            return result
        error = _shell_error(page)
        if error:
            raise PageError(error)
        time.sleep(.75)
    return _net_report(last)


def check_network(timeout=28, *, port=None, token=None):
    if port is None and token is None:
        return _run(COFFEE, _read_network, _NET_NOTE, timeout)
    note = "通过所选线路检测出口。临时浏览器的 DNS 和 WebRTC 流量可能使用其他出口。"
    return _run(COFFEE, _read_network, note, timeout, (port,token))
