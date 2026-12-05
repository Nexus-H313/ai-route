"""Compare paired Gemini / Antigravity measurements. Latencies and timestamps use seconds."""

from dataclasses import asdict, dataclass
import math
from numbers import Real


ENDPOINTS = ("gemini", "antigravity")
WINDOW_SECONDS = 24 * 3600
MAX_SAMPLES = 12
FRESH_SECONDS = 90 * 60
PAIR_GAP_SECONDS = 20 * 60
DWELL_SECONDS = 30 * 60
MIN_SUCCESS_RATE = 0.80
MAX_TAIL_SECONDS = 5.0
FAILURE_PENALTY_SECONDS = 8.0
MIN_TRANSPORT_BYTES = 2048
MIN_PAIRED_TRANSPORT_BYTES = 6144
HIGH_RETRANS = 0.15
LOW_RETRANS = 0.02
RETRANS_PENALTY_SECONDS = 1.0


@dataclass(frozen=True)
class Stats:
    samples: int
    successes: int
    success_rate: float | None
    gemini_rate: float | None
    antigravity_rate: float | None
    gemini_p90: float | None
    antigravity_p90: float | None
    tail_seconds: float | None
    score: float | None
    last_ts: float | None
    ready: bool
    retrans_ratio: float | None = None
    transport_samples: int = 0
    transport_level: str | None = None
    service_ready: bool = False

    def as_dict(self):
        return asdict(self)


@dataclass
class Decision:
    target: str | None
    reason: str
    stats: dict[str, Stats]

    def as_dict(self):
        return asdict(self)


def _valid_number(value):
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def _rounds(entries, now):
    # One timestamp identifies one test of a node. Ignore incomplete observations
    # (e.g. an interrupted scan); None is an explicit failed endpoint probe.
    by_time = {}
    for row in entries:
        if not isinstance(row, dict) or not _valid_number(row.get("ts")):
            continue
        ts = row["ts"]
        if not now - WINDOW_SECONDS <= ts <= now:
            continue
        if any(key not in row for key in ENDPOINTS):
            continue
        if any(row[k] is not None and (not _valid_number(row[k]) or row[k] < 0) for k in ENDPOINTS):
            continue
        by_time[ts] = row
    return [by_time[t] for t in sorted(by_time)[-MAX_SAMPLES:]]


def _ok(row):
    return all(row[key] is not None for key in ENDPOINTS)


def _p90(values):
    if not values:
        return None
    values = sorted(values)
    return values[math.ceil(len(values) * 0.9) - 1]


def _transport(rows, now):
    # Each round opens fresh relay connections. Require consecutive observations;
    # a sample from another day or a transport we cannot observe is not evidence.
    observations = []
    # Full subscription scans only test the service. Ignore those rows when
    # looking for TCP samples, but count an attempted, unavailable TCP sample.
    attempts = [row for row in rows if "transport" in row][-2:]
    for row in attempts:
        data = row.get("transport")
        if not isinstance(data, dict) or now - row["ts"] > FRESH_SECONDS:
            continue
        sent, retrans, flows = (data.get(key) for key in ("sent", "retrans", "flows"))
        if not all(type(v) is int for v in (sent, retrans, flows)):
            continue
        if flows > 0 and sent >= MIN_TRANSPORT_BYTES and 0 <= retrans <= sent:
            observations.append((sent, retrans))
    if not observations:
        return None, 0, None
    total = sum(sent for sent, _ in observations)
    ratio = sum(retrans for _, retrans in observations) / total
    level = None
    if (len(observations) == 2 and total >= MIN_PAIRED_TRANSPORT_BYTES
            and attempts[1]["ts"] - attempts[0]["ts"] <= PAIR_GAP_SECONDS):
        fractions = [retrans / sent for sent, retrans in observations]
        if min(fractions) >= HIGH_RETRANS:
            level = "high"
        elif max(fractions) <= LOW_RETRANS:
            level = "low"
    return ratio, len(observations), level


def _stats(rows, now):
    count = len(rows)
    if not count:
        return Stats(0, 0, None, None, None, None, None, None, None, None, False)
    good = sum(_ok(row) for row in rows)
    successes = [[r[k] for r in rows if r[k] is not None] for k in ENDPOINTS]
    gemini_p90, antigravity_p90 = map(_p90, successes)
    rate = good / count
    ratio, transport_samples, level = _transport(rows, now)
    tail = score = None
    if gemini_p90 is not None and antigravity_p90 is not None:
        tail = max(gemini_p90, antigravity_p90)
        score = tail + FAILURE_PENALTY_SECONDS * (1 - rate)
        if level == "high":
            score += RETRANS_PENALTY_SECONDS
    last = rows[-1]["ts"]
    service_ready = (count >= 3 and all(_ok(r) for r in rows[-3:]) and rate >= MIN_SUCCESS_RATE
                     and now - last <= FRESH_SECONDS and tail is not None and tail <= MAX_TAIL_SECONDS)
    ready = service_ready and level != "high"
    return Stats(count, good, rate, len(successes[0]) / count, len(successes[1]) / count,
                 gemini_p90, antigravity_p90, tail, score, last, ready, ratio,
                 transport_samples, level, service_ready)


def assess(history, eligible, now):
    """Map selectable node names to Stats. Unknown and unmeasured rates are None."""
    return {name: _stats(_rounds(history.get(name, []), now), now) for name in eligible}


def _recent_advantage(candidate, current):
    # At least two independent paired comparisons must support a speed-based move.
    for test, base in zip(candidate[-2:], current[-2:]):
        if abs(test["ts"] - base["ts"]) > PAIR_GAP_SECONDS:
            return False
        if _ok(base) and max(test[k] for k in ENDPOINTS) >= 0.90 * max(base[k] for k in ENDPOINTS):
            return False
    return True


def _service_score(s):
    # Unknown/UDP transport must meet the original service improvement margin.
    return s.tail_seconds + FAILURE_PENALTY_SECONDS * (1 - s.success_rate)


def _paired_transport(candidate_rows, base_rows):
    # A fresh full-scan response cannot refresh the timestamp of an older TCP
    # observation. Only compare confirmed high/low samples from similar times.
    times = [[r["ts"] for r in rows if "transport" in r][-2:] for rows in (candidate_rows, base_rows)]
    return all(abs(a - b) <= PAIR_GAP_SECONDS for a, b in zip(*times))


def decide(history, eligible, current, now, *, last_switch=0, manual_until=0, diversity=None,
           stable_primary=False, failover_only=False, same_region=()):
    """Return a suggested switch without mutating measurements or the selector.

    history[name] stores dicts with ts, gemini and antigravity. A missing key
    means unmeasured, None means an observed failure, a number means a successful
    duration in seconds. manual_until is an absolute timestamp.
    """
    rows = {name: _rounds(history.get(name, []), now) for name in eligible}
    stats = {name: _stats(tests, now) for name, tests in rows.items()}
    def stay(reason):
        return Decision(None, reason, stats)
    if now < manual_until:
        return stay("尊重手动选线，暂缓自动切换")
    if current not in rows:
        return stay("当前选择不在可测的实际节点中，保留用户选择")
    base = stats[current]
    if base.samples < 2 or now - base.last_ts > FRESH_SECONDS:
        return stay("当前线路缺少近期对照，继续采样")
    base_rows = rows[current]
    outage = all(not _ok(r) and now - r["ts"] <= FRESH_SECONDS for r in base_rows[-2:])
    if failover_only and not outage:
        return stay("保留当前主线，连续两轮有入口失败时才自动换线")
    established = stable_primary and last_switch > 0
    high_retrans = base.transport_level == "high"
    if not outage and not (established and high_retrans) and last_switch > 0 and now - last_switch < DWELL_SECONDS:
        return stay("当前线路处于 30 分钟最短驻留期")
    candidates = [(name, s) for name, s in stats.items() if name != current
                  and (s.ready or (outage and s.service_ready))
                  and abs(s.last_ts - base.last_ts) <= PAIR_GAP_SECONDS]
    prefer_low = outage or base.transport_level == "high"
    path_order = diversity if outage and diversity else {}
    candidates.sort(key=lambda x: (not x[1].ready, x[0] not in same_region, path_order.get(x[0], (False, False)),
                                   prefer_low and x[1].transport_level != "low", x[1].score,
                                   -x[1].success_rate, -x[1].samples, x[0]))
    if not candidates:
        return stay("没有同时满足近期双端成功、响应耗时和入口重传条件的备选线路")
    if outage:
        if not candidates[0][1].ready:
            return Decision(candidates[0][0], "应急切换：当前线路连续两轮有端点失败，仅余双端可达但入口高重传的候选", stats)
        return Decision(candidates[0][0], "当前线路连续两轮有端点失败，候选线路已连续三轮双端成功", stats)
    if established and base.ready:
        return stay("当前线路持续达标，继续使用主线")
    if base.samples < 3 or base.score is None:
        return stay("等待当前线路完成足够的对照轮次")
    for name, s in candidates:
        if s.success_rate < base.success_rate:
            continue
        if (base.transport_level == "high" and s.transport_level == "low"
                and s.gemini_rate >= base.gemini_rate and s.antigravity_rate >= base.antigravity_rate
                and _paired_transport(rows[name], base_rows)):
            return Decision(name, "当前入口连续两轮 TCP 重传偏高，候选两轮低重传且双端成功率相当或更高", stats)
        service_score = _service_score(base)
        advantage = service_score - _service_score(s)
        if advantage < max(0.20, service_score * 0.20):
            continue
        repeated_failures = base.samples - base.successes >= 2 and s.success_rate - base.success_rate >= 0.15
        if repeated_failures or _recent_advantage(rows[name], base_rows):
            return Decision(name, "候选双端成功更可靠且故障反复出现" if repeated_failures
                            else "候选连续两轮较快，综合评分改善至少 20% 和 0.20 秒", stats)
    return stay("未发现可靠性相当且持续明显更快的候选线路")
