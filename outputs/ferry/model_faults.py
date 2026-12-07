"""Read new Antigravity model transport failures. Only return fixed reason codes."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import re
import time

import platform_ops

DEFAULT_LOG = platform_ops.default_antigravity_log()
MAX_READ = 256 * 1024
MAX_LINE = 8192
MAX_AGE = 120

# The same file contains unrelated monitor tasks, signal connections and successes.
PREFIX = (
    r"^(?:ERROR: logging before google\.Init: )?[IWEF](\d{4}) (\d\d:\d\d:\d\d\.\d{1,6})"
    r"\s+(\d+) "
)
RUNNER = re.compile(PREFIX + r"run\.go:\d+\] Run: attempt \d+ failed \(")
REGION = re.compile(
    PREFIX + r"(?:errorreport|run)\.go:\d+\] (?:agent executor error: )?generating and executing: "
    r"transport error \(InvalidArgument, HTTP 400\): User location is not supported for the API use\b",
    re.IGNORECASE,
)
TOKEN = re.compile(
    PREFIX + r'server\.go:\d+\] Failed to get OAuth token: failed to compute token: '
    r'Post "https://oauth2\.googleapis\.com/token": '
)
POST = re.compile(
    r'^request failed: Post "https://(?:daily-)?cloudcode-pa\.googleapis\.com/'
    r'v1internal:streamGenerateContent(?:\?[^"\s]*)?": '
)
ERRORS = (
    ("tcp-reset", "connection reset by peer"),
    ("tls-timeout", "tls handshake timeout"),
    ("tcp-closed", "use of closed network connection"),
    ("broken-pipe", "broken pipe"),
    ("io-timeout", "i/o timeout"),
    ("io-timeout", "connection timed out"),
    ("eof", "eof"),
)


def _transport_reason(reason):
    reason = reason.strip().lower()
    if "cancel" in reason or "context deadline exceeded" in reason:
        return None
    if reason.startswith(("read tcp ", "write tcp ", "dial tcp ", "net/http: ")):
        reason = reason.rsplit(": ", 1)[-1]
    for code, phrase in ERRORS:
        if reason == phrase:
            return code
    if reason == "unexpected eof":
        return "eof"
    return None


def _classify(line):
    region = REGION.match(line)
    if region:
        return region, "region-block"
    match = TOKEN.match(line)
    if match:
        code = _transport_reason(line[match.end():])
        return match, "oauth-" + code if code else None
    match = RUNNER.match(line)
    if not match:
        return None, None
    reason, sep, _ = line[match.end():].partition("), retrying in ")
    if not sep:
        return None, None
    stream_prefix = "stream reading error: "
    post = POST.match(reason)
    if post:
        reason = reason[post.end():]
    elif reason.startswith(stream_prefix):
        reason = reason[len(stream_prefix):]
    else:
        return None, None
    return match, _transport_reason(reason)


def classify(line):
    """Classify a runner or OAuth transport failure without retaining log text."""
    return _classify(line)[1]


def _recent_timestamp(match, now):
    local = datetime.fromtimestamp(now)
    stamp = match[1] + " " + match[2]
    # Glog timestamps are local time without a year. Handle a year boundary.
    for year in (local.year, local.year - 1):
        try:
            value = datetime.strptime(str(year) + stamp, "%Y%m%d %H:%M:%S.%f").timestamp()
        except (OverflowError, ValueError, OSError):
            continue
        if -1 <= now - value <= MAX_AGE:
            return value
    return None


@dataclass
class _Cursor:
    identity: tuple
    offset: int
    anchor: bytes  # Short preceding suffix for copy-truncate detection. In memory only.


class ModelFaultTail:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else DEFAULT_LOG
        self.started = time.time()
        self.region_time = 0
        self.cursor = None
        self.discard_prefix = False
        self.seen = deque(maxlen=256)
        try:
            with self.path.open("rb") as f:
                info = os.fstat(f.fileno())
                self._remember(f, info, info.st_size)
                self.discard_prefix = bool(self.cursor.anchor and not self.cursor.anchor.endswith(b"\n"))
        except OSError:
            pass

    def _remember(self, f, info, offset):
        start = max(0, offset - 32)
        f.seek(start)
        self.cursor = _Cursor((info.st_dev, info.st_ino), offset, f.read(offset - start))

    def poll(self):
        """Return new failures once. Discard stale input and bound work per poll."""
        try:
            with self.path.open("rb") as f:
                info = os.fstat(f.fileno())
                cursor = self.cursor
                start = 0
                if cursor and cursor.identity == (info.st_dev, info.st_ino) and cursor.offset <= info.st_size:
                    f.seek(cursor.offset - len(cursor.anchor))
                    if f.read(len(cursor.anchor)) == cursor.anchor:
                        start = cursor.offset
                if not start:
                    self.discard_prefix = False
                if info.st_size - start > MAX_READ:
                    start = info.st_size - MAX_READ
                    self.discard_prefix = True
                f.seek(start)
                raw = f.read(info.st_size - start)
                end = raw.rfind(b"\n") + 1
                # A partial line is reread on the next poll. Skip oversize lines.
                if len(raw) - end > MAX_LINE:
                    offset = start + len(raw)
                    skip_next = True
                else:
                    offset = start + end
                    skip_next = self.discard_prefix and not end
                self._remember(f, info, offset)
        except OSError:
            return []
        skip_first = self.discard_prefix
        self.discard_prefix = skip_next
        reasons = []
        now = time.time()
        for record in raw[:end].split(b"\n"):
            if skip_first:
                skip_first = False
                continue
            if not record or len(record) > MAX_LINE:
                continue
            line = record.decode("utf-8", errors="replace").rstrip("\r")
            match, reason = _classify(line)
            if reason is None:
                continue
            ts = _recent_timestamp(match, now)
            if ts is None or ts < self.started:
                continue
            key = (ts, match[3], reason)
            if key not in self.seen:
                self.seen.append(key)
                if reason == "region-block":
                    self.region_time = max(self.region_time, ts)
                reasons.append(reason)
        return reasons
