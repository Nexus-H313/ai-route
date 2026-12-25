"""Compare paired service endpoint measurements. Latencies and timestamps use seconds."""

from dataclasses import asdict, dataclass
import math
from numbers import Real
import re

from targets import ENDPOINT_SLOTS, LEGACY_ENDPOINT_SLOTS, slot_values


SLOTS = ENDPOINT_SLOTS
ENDPOINTS = LEGACY_ENDPOINT_SLOTS
WINDOW_SECONDS = 24 * 3600
MAX_SAMPLES = 12
FRESH_SECONDS = 90 * 60
PAIR_GAP_SECONDS = 20 * 60
DWELL_SECONDS = 30 * 60
MIN_SUCCESS_RATE = 0.80
MAX_TAIL_SECONDS = 5.0
SLOW_TAIL_SECONDS = 2.5
FAILURE_PENALTY_SECONDS = 8.0
MIN_TRANSPORT_BYTES = 2048
MIN_PAIRED_TRANSPORT_BYTES = 6144
HIGH_RETRANS = 0.15
LOW_RETRANS = 0.02
RETRANS_PENALTY_SECONDS = 1.0
LOW_COST_MAX = 1.0
MAX_MULTIPLIER = 20.0

_MULT_PATTERNS = (
    re.compile(r"(?:倍率|流量倍率)\s*[:：]?\s*(\d{1,2}(?:\.\d{1,2})?)(?![\d.])"),
    re.compile(r"(?<![A-Za-z0-9.:])[xX×\*]\s*(\d{1,2}(?:\.\d{1,2})?)(?![A-Za-z0-9.])"),
    re.compile(r"(?<![A-Za-z0-9.:])(\d{1,2}(?:\.\d{1,2})?)\s*(?:[xX×](?![A-Za-z0-9.])|倍率?)"),
)


def node_multiplier(name):
    """Parse traffic multiplier from a node name (e.g. x0.1, 1.5倍, x2.0). Defaults to 1.0."""
    text = str(name or "")
    for pattern in _MULT_PATTERNS:
        for match in pattern.finditer(text):
            try:
                value = float(match.group(1))
            except ValueError:
                continue
            if 0.0 <= value <= MAX_MULTIPLIER:
                return round(value, 2)
    return 1.0


def is_high_cost(name):
    """Return True when a node advertises a traffic multiplier strictly above 1.0x."""
    return node_multiplier(name) > LOW_COST_MAX


def format_multiplier(value):
    """Format a parsed traffic multiplier cleanly (e.g. 2.0 -> '2x', 0.1 -> '0.1x')."""
    num = round(float(value), 2)
    text = f"{num:.2f}".rstrip("0").rstrip(".")
    return f"{text}x"


@dataclass(frozen=True)
class Stats:
    samples: int
    successes: int
    success_rate: float | None
    primary_rate: float | None
    secondary_rate: float | None
    primary_p90: float | None
    secondary_p90: float | None
    tail_seconds: float | None
    score: float | None
    last_ts: float | None
    ready: bool
    retrans_ratio: float | None = None
    transport_samples: int = 0
    transport_level: str | None = None
    service_ready: bool = False

    @property
    def gemini_rate(self):
        return self.primary_rate

    @property
    def antigravity_rate(self):
        return self.secondary_rate

    @property
    def gemini_p90(self):
        return self.primary_p90

    @property
    def antigravity_p90(self):
        return self.secondary_p90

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
        pair = slot_values(row)
        if pair is None:
            continue
        if any(v is not None and (not _valid_number(v) or v < 0) for v in pair):
            continue
        by_time[ts] = row
    return [by_time[t] for t in sorted(by_time)[-MAX_SAMPLES:]]


def _ok(row):
    pair = slot_values(row)
    return pair is not None and all(v is not None for v in pair)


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
    pairs = [slot_values(row) for row in rows]
    good = sum(all(v is not None for v in pair) for pair in pairs)
    primary_ok = [p[0] for p in pairs if p[0] is not None]
    secondary_ok = [p[1] for p in pairs if p[1] is not None]
    primary_p90, secondary_p90 = _p90(primary_ok), _p90(secondary_ok)
    rate = good / count
    ratio, transport_samples, level = _transport(rows, now)
    tail = score = None
    if primary_p90 is not None and secondary_p90 is not None:
        tail = max(primary_p90, secondary_p90)
        score = tail + FAILURE_PENALTY_SECONDS * (1 - rate)
        if level == "high":
            score += RETRANS_PENALTY_SECONDS
    last = rows[-1]["ts"]
    service_ready = (count >= 3 and all(_ok(r) for r in rows[-3:]) and rate >= MIN_SUCCESS_RATE
                     and now - last <= FRESH_SECONDS and tail is not None and tail <= MAX_TAIL_SECONDS)
    ready = service_ready and level != "high"
    return Stats(count, good, rate, len(primary_ok) / count, len(secondary_ok) / count,
                 primary_p90, secondary_p90, tail, score, last, ready, ratio,
                 transport_samples, level, service_ready)


def assess(history, eligible, now):
    """Map selectable node names to Stats. Unknown and unmeasured rates are None."""
    return {name: _stats(_rounds(history.get(name, []), now), now) for name in eligible}


def _recent_advantage(candidate, current):
    # At least two independent paired comparisons must support a speed-based move.
    for test, base in zip(candidate[-2:], current[-2:]):
        if abs(test["ts"] - base["ts"]) > PAIR_GAP_SECONDS:
            return False
        if _ok(base) and max(slot_values(test)) >= 0.90 * max(slot_values(base)):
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
           stable_primary=False, failover_only=False, same_region=(), blocked=(), avoid_region=(),
           cost_mode="balanced"):
    """Return a suggested switch without mutating measurements or the selector.

    history[name] stores dicts with ts and either primary/secondary or legacy
    gemini/antigravity keys. Missing keys mean unmeasured, None means an
    observed failure, a number means a successful duration in seconds.
    manual_until is an absolute timestamp.
    """
    rows = {name: _rounds(history.get(name, []), now) for name in eligible}
    stats = {name: _stats(tests, now) for name, tests in rows.items()}
    def stay(reason):
        return Decision(None, reason, stats)
    if current not in rows:
        return stay("当前选择不在可测的实际节点中，保留用户选择")
    base = stats[current]
    if base.samples < 2 or now - base.last_ts > FRESH_SECONDS:
        if now < manual_until:
            return stay("尊重手动选线，暂缓自动切换")
        return stay("当前线路缺少近期对照，继续采样")
    base_rows = rows[current]
    outage = all(not _ok(r) and now - r["ts"] <= FRESH_SECONDS for r in base_rows[-2:])
    model_refused = current in blocked
    if failover_only and not outage and not model_refused:
        if now < manual_until:
            return stay("尊重手动选线，暂缓自动切换")
        return stay("保留当前主线，连续两轮有入口失败时才自动换线")
    established = stable_primary and last_switch > 0
    high_retrans = base.transport_level == "high"
    slow_base = base.tail_seconds is not None and base.tail_seconds > SLOW_TAIL_SECONDS
    manual_hold = now < manual_until
    cost_aware = cost_mode in ("prefer_low", "low_only")
    strict_low = cost_mode == "low_only"
    mults = {name: node_multiplier(name) for name in rows}
    base_high_cost = mults[current] > LOW_COST_MAX
    if (not model_refused and not outage and not manual_hold and not slow_base
            and not (established and high_retrans)
            and not (cost_aware and base_high_cost)
            and last_switch > 0 and now - last_switch < DWELL_SECONDS):
        return stay("当前线路处于 30 分钟最短驻留期")
    candidates = [(name, s) for name, s in stats.items() if name != current and name not in blocked
                  and (s.ready or (outage and s.service_ready))
                  and abs(s.last_ts - base.last_ts) <= PAIR_GAP_SECONDS]
    prefer_low = model_refused or outage or base.transport_level == "high"
    path_order = diversity if outage and diversity else {}
    effective_same = () if (model_refused and current in avoid_region) else same_region
    candidates.sort(key=lambda x: (not x[1].ready, x[0] in avoid_region,
                                   cost_aware and mults[x[0]] > LOW_COST_MAX,
                                   mults[x[0]] if (cost_aware and mults[x[0]] > LOW_COST_MAX) else 0.0,
                                   x[0] not in effective_same,
                                   path_order.get(x[0], (False, False)),
                                   prefer_low and x[1].transport_level != "low", x[1].score,
                                   -x[1].success_rate, -x[1].samples,
                                   mults[x[0]] if cost_aware else 0.0, x[0]))
    if model_refused:
        if candidates:
            target = candidates[0][0]
            suffix = f"（暂无可用低倍率备线，临时使用 {format_multiplier(mults[target])} 应急）" if (cost_aware and mults[target] > LOW_COST_MAX) else ""
            return Decision(target, "当前线路地区不受支持或被地区限制，切换到已复核的候选" + suffix, stats)
        return stay("当前线路地区不受支持或被地区限制，暂未找到已复核的可用备线")
    if not candidates:
        return stay("尊重手动选线，暂缓自动切换" if manual_hold else "没有同时满足近期双端成功、响应耗时和入口重传条件的备选线路")
    if outage:
        target = candidates[0][0]
        cost_note = f"（暂用 {format_multiplier(mults[target])} 应急）" if (cost_aware and mults[target] > LOW_COST_MAX) else ""
        if not candidates[0][1].ready:
            prefix = "应急切换：手动所选线路连续两轮有端点失败" if manual_hold else "应急切换：当前线路连续两轮有端点失败"
            return Decision(target, prefix + "，仅余双端可达但入口高重传的候选" + cost_note, stats)
        if manual_hold:
            return Decision(target, "手动所选线路连续两轮有端点失败，优先保障可用并切换至已连续三轮双端成功的候选" + cost_note, stats)
        return Decision(target, "当前线路连续两轮有端点失败，候选线路已连续三轮双端成功" + cost_note, stats)
    if cost_aware and base_high_cost and not manual_hold:
        for name, s in candidates:
            if (mults[name] <= LOW_COST_MAX and s.ready
                    and s.tail_seconds is not None and s.tail_seconds <= SLOW_TAIL_SECONDS):
                return Decision(
                    name,
                    f"当前线路为高倍率（{format_multiplier(mults[current])}），切回低倍率达标线路（{format_multiplier(mults[name])}）以节省流量",
                    stats,
                )
    if established and base.ready and not slow_base:
        return stay("当前线路持续达标，继续使用主线")
    if base.samples < 3 or base.score is None:
        return stay("尊重手动选线，暂缓自动切换" if manual_hold else "等待当前线路完成足够的对照轮次")
    # Preserve geo stability when the active route is already healthy and fast:
    # only cross regions when the active route is degraded or genuinely slow.
    allow_cross_region = not same_region or not base.ready or slow_base
    for name, s in candidates:
        if cost_aware and not base_high_cost and mults[name] > LOW_COST_MAX:
            if strict_low or (base.ready and not slow_base):
                continue
        if not allow_cross_region and name not in same_region:
            continue
        if s.success_rate < base.success_rate:
            continue
        if (base.transport_level == "high" and s.transport_level == "low"
                and s.primary_rate >= base.primary_rate and s.secondary_rate >= base.secondary_rate
                and _paired_transport(rows[name], base_rows)):
            prefix = "手动所选线路" if manual_hold else "当前入口"
            return Decision(name, prefix + "连续两轮 TCP 重传偏高，候选两轮低重传且双端成功率相当或更高", stats)
        service_score = _service_score(base)
        advantage = service_score - _service_score(s)
        if advantage < max(0.20, service_score * 0.20):
            continue
        repeated_failures = base.samples - base.successes >= 2 and s.success_rate - base.success_rate >= 0.15
        if repeated_failures or _recent_advantage(rows[name], base_rows):
            if repeated_failures:
                reason = "候选双端成功更可靠且故障反复出现"
            elif manual_hold:
                reason = "手动所选线路偏慢，候选连续两轮较快，综合评分改善至少 20% 和 0.20 秒"
            else:
                reason = "候选连续两轮较快，综合评分改善至少 20% 和 0.20 秒"
            return Decision(name, reason, stats)
    return stay("尊重手动选线，暂缓自动切换" if manual_hold else "未发现可靠性相当且持续明显更快的候选线路")
