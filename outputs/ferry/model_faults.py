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
DEFAULT_CLI_LOG_DIR = platform_ops.default_antigravity_cli_log_dir()
CLI_LOG_GLOB = "cli-*.log"
MAX_EXTRA_FILES = 4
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


class _FileTail:
    def __init__(self, path, *, seek_end=True):
        self.path = Path(path)
        self.cursor = None
        self.discard_prefix = False
        if seek_end:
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

    def read_lines(self):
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
        lines = []
        for record in raw[:end].split(b"\n"):
            if skip_first:
                skip_first = False
                continue
            if not record or len(record) > MAX_LINE:
                continue
            lines.append(record.decode("utf-8", errors="replace").rstrip("\r"))
        return lines


class ModelFaultTail:
    def __init__(self, path=None, *, extra_log_dirs=None):
        self.path = Path(path) if path is not None else DEFAULT_LOG
        self.started = time.time()
        self.region_time = 0
        self.seen = deque(maxlen=256)
        self._primary = _FileTail(self.path, seek_end=True)
        if extra_log_dirs is not None:
            self._extra_dirs = tuple(Path(d) for d in extra_log_dirs)
        elif path is None:
            self._extra_dirs = (DEFAULT_CLI_LOG_DIR,)
        else:
            self._extra_dirs = ()
        self._extra_tails = {}
        self._sync_extra_tails(initial=True)

    @property
    def cursor(self):
        return self._primary.cursor

    @property
    def discard_prefix(self):
        return self._primary.discard_prefix

    def _sync_extra_tails(self, *, initial):
        if not self._extra_dirs:
            return
        candidates = []
        cutoff = self.started - 86400
        for folder in self._extra_dirs:
            try:
                entries = list(folder.glob(CLI_LOG_GLOB))
            except OSError:
                continue
            for candidate in entries:
                try:
                    st = candidate.stat()
                except OSError:
                    continue
                if st.st_mtime >= cutoff:
                    candidates.append((st.st_mtime, candidate))
        candidates.sort(key=lambda item: item[0], reverse=True)
        active = {candidate for _, candidate in candidates[:MAX_EXTRA_FILES]}
        for stale in list(self._extra_tails):
            if stale not in active:
                del self._extra_tails[stale]
        for candidate in active:
            if candidate not in self._extra_tails:
                self._extra_tails[candidate] = _FileTail(candidate, seek_end=initial)

    def poll(self):
        """Return new failures once. Discard stale input and bound work per poll."""
        self._sync_extra_tails(initial=False)
        reasons = []
        now = time.time()
        for follower in (self._primary, *self._extra_tails.values()):
            for line in follower.read_lines():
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
