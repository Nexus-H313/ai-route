"""Fixed, anonymous service checks. A validated authentication rejection is expected."""
from dataclasses import dataclass
from html import unescape
import json
import re
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Endpoint:
    label: str
    url: str
    check: str
    post: bool = False
    headers: tuple = ()
    max_bytes: int = 0


@dataclass(frozen=True)
class Preset:
    title: str
    description: str
    endpoints: tuple

    @property
    def labels(self):
        return tuple(endpoint.label for endpoint in self.endpoints)

    @property
    def hosts(self):
        return tuple(urlsplit(endpoint.url).hostname for endpoint in self.endpoints)


DEFAULT_PRESET = "gemini"
ENDPOINT_SLOTS = ("primary", "secondary")
LEGACY_ENDPOINT_SLOTS = ("gemini", "antigravity")

# Officially unsupported ISO 3166-1 alpha-2 territories checked before latency ranking.
_COMMON_UNSUPPORTED_COUNTRIES = frozenset({"CN", "HK", "MO", "RU", "BY", "CU", "IR", "KP", "SY"})
UNSUPPORTED_COUNTRIES = {
    "gemini": _COMMON_UNSUPPORTED_COUNTRIES,
    "claude": _COMMON_UNSUPPORTED_COUNTRIES | frozenset({"AF"}),
    "openai": _COMMON_UNSUPPORTED_COUNTRIES | frozenset({"AF", "VE"}),
}


def is_country_supported(preset, country):
    """Return False when an exit country is officially unsupported for the given AI preset."""
    if not country:
        return True
    return str(country).strip().upper() not in UNSUPPORTED_COUNTRIES.get(preset, _COMMON_UNSUPPORTED_COUNTRIES)


def slot_values(row):
    """Read the two endpoint values from canonical or legacy keys, or None if incomplete."""
    if not isinstance(row, dict):
        return None
    if all(key in row for key in ENDPOINT_SLOTS):
        return row["primary"], row["secondary"]
    if all(key in row for key in LEGACY_ENDPOINT_SLOTS):
        return row["gemini"], row["antigravity"]
    return None


def slot_errors(row):
    """Read the two endpoint error strings from canonical or legacy keys."""
    if not isinstance(row, dict):
        return ["", ""]
    keys = (ENDPOINT_SLOTS if any(k in row or k + "_error" in row for k in ENDPOINT_SLOTS)
            else LEGACY_ENDPOINT_SLOTS)
    return [row.get(k + "_error", "") for k in keys]


PRESETS = {
    "gemini": Preset(
        "gemini",
        "检测 Gemini 网页和 Antigravity 模型认证入口。实际对话与模型生成时间另计。",
        (Endpoint("Gemini", "https://gemini.google.com/app", "gemini-page", max_bytes=32768),
         Endpoint("Antigravity", "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent",
                  "antigravity-auth", post=True))),
    "claude": Preset(
        "claude",
        "检测 claude.ai 同域公开资源和 Anthropic Messages 认证入口。登录页的人机验证、账号资格与生成时间另计。",
        (Endpoint("Claude 主站资源", "https://claude.ai/robots.txt", "claude-public"),
         Endpoint("Messages API", "https://api.anthropic.com/v1/messages", "anthropic-auth",
                  post=True, headers=("anthropic-version: 2023-06-01",)))),
    "openai": Preset(
        "gpt",
        "检测 ChatGPT 主页和使用 ChatGPT 账号登录的 Codex Responses 认证入口。API Key 模式使用其他入口。",
        (Endpoint("ChatGPT", "https://chatgpt.com/", "chatgpt-page", max_bytes=32768),
         Endpoint("Codex", "https://chatgpt.com/backend-api/codex/responses", "codex-auth", post=True))),
}


_GEMINI_META_RE = re.compile(
    r"""<meta\b[^>]*(?:(?:property|name)\s*=\s*["'](?:og:site_name|application-name|apple-mobile-web-app-title)["'][^>]*content\s*=\s*["'][^"']*gemini[^"']*["']|content\s*=\s*["'][^"']*gemini[^"']*["'][^>]*(?:property|name)\s*=\s*["'](?:og:site_name|application-name|apple-mobile-web-app-title)["'])""",
    re.I,
)


def _page_text(body):
    page = body.decode("utf-8", errors="replace")
    title_tag = re.search(r"<title\b[^>]*>(.*?)</title\s*>", page, re.I | re.S)
    title = unescape(title_tag[1]).casefold() if title_tag else ""
    # Legitimate application scripts can contain translated restriction messages.
    # Strip both complete and truncated trailing script/style blocks.
    visible = re.sub(r"<(script|style|template|noscript)\b[^>]*>.*?</\1\s*>", " ", page,
                     flags=re.I | re.S)
    visible = re.sub(r"<(script|style|template|noscript)\b[^>]*>.*$", " ", visible,
                     flags=re.I | re.S)
    visible = " ".join(unescape(re.sub(r"<[^>]+>", " ", visible)).casefold().split())[:12000]
    return title, visible, page


def _restriction(text):
    if ("user location is not supported for the api use" in text or
            re.search(r"gemini\s*(?:目前|目前尚|暂时|暫時|尚)?\s*(?:不支持|不支援|尚未支援)"
                      r"\s*(?:您|你)所在的?地[区區]", text)):
        return "region-block"
    if any(s in text for s in ("unsupported_country_region_territory",
                               "not supported in your country", "not supported in your region",
                               "not available in your country", "not available in your region",
                               "unavailable in your country", "unavailable in your region",
                               "country, region, or territory not supported")):
        return "region-block"
    if re.search(r"(?:gemini(?: apps?)?|this (?:app|service)) (?:is (?:currently )?not|isn[’']t)"
                 r" (?:(?:currently|yet) )?(?:available|supported) (?:in|at) (?:your|this)"
                 r" (?:region|country|location)", text):
        return "region-block"
    if any(s in text for s in ("our systems have detected unusual traffic", "verify you are human",
                               "verify that you are human", "verify that you're not a robot",
                               "performing security verification")):
        return "challenge"
    return ""


def validate(endpoint, code, content_type, body):
    """Return an empty string only for the expected service-specific response."""
    media = content_type.lower().partition(";")[0].strip()
    title = ""
    page = ""
    data = None
    if media == "text/html":
        title, visible, page = _page_text(body)
        if title.strip().rstrip(".… ") == "just a moment":
            return "challenge"
        rejection = _restriction(visible)
        if rejection:
            return rejection
    elif media == "application/json" or media.endswith("+json"):
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            pass
        if code in (400, 403):
            restriction = _restriction(body[:8192].decode("utf-8", errors="replace").casefold())
            if restriction:
                return restriction
    expected = 401 if endpoint.post else 200
    if code != expected:
        return f"http-{code}"
    if endpoint.check in ("gemini-page", "chatgpt-page"):
        if media != "text/html":
            return "unexpected-content-type"
        if endpoint.check == "gemini-page":
            return "" if ("gemini" in title or _GEMINI_META_RE.search(page)) else "unexpected-page"
        return "" if "chatgpt" in title else "unexpected-page"
    if endpoint.check == "claude-public":
        if media != "text/plain":
            return "unexpected-content-type"
        if re.search(rb"(?im)^user-agent:[ \t]*\*[ \t]*\r?$", body) and re.search(
                rb"(?im)^(?:disallow|allow):", body):
            return ""
        return "unexpected-public-resource"
    if data is None:
        return "unexpected-auth-response"
    if endpoint.check == "antigravity-auth":
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            error = entry.get("error") if isinstance(entry, dict) else None
            if isinstance(error, dict) and error.get("code") == 401 and error.get("status") == "UNAUTHENTICATED":
                return ""
    elif endpoint.check == "codex-auth" and isinstance(data, dict):
        if data.get("detail") == "Unauthorized":
            return ""
        err = data.get("error")
        if isinstance(err, dict) and err.get("code") in ("invalid_api_key", "missing_authentication", "invalid_token"):
            return ""
    elif endpoint.check == "anthropic-auth" and isinstance(data, dict):
        error = data.get("error")
        if data.get("type") == "error" and isinstance(error, dict) and error.get("type") == "authentication_error":
            return ""
    return "unexpected-auth-response"
