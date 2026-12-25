"""Windows auto-update checker and SHA-256 verified Inno Setup launcher."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import platform_ops
import storage
import subscription

REPO = "Nexus-H313/ai-route"
LATEST_API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{REPO}/releases"
SETUP_ASSET = "ferry-windows-x86_64-setup.exe"
CHECKSUM_ASSET = "SHA256SUMS.txt"
FALLBACK_VERSION = "0.4.5"
AUTO_INTERVAL_SECONDS = 6 * 3600
CACHE_FRESH_SECONDS = 120
STATE_FILE = "update-check.json"

_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-.](.+))?$", re.IGNORECASE)
_SHA256_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:"
    r"Ferry\s*桌面安装包"
    r"|[-*•]\s*(?:\*\*)?(?:Windows\s*10/11|Linux\s*\(Ubuntu|Linux\s*免\s*sudo)"
    r"|(?:\*\*)?Full\s+Changelog(?:\*\*)?\s*:"
    r"|#{1,3}\s*What'?s\s+Changed\s*$"
    r")",
    re.IGNORECASE,
)
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200


class UpdateError(RuntimeError):
    """Raised when checking, downloading, or verifying an update fails."""


class UpdateCancelled(UpdateError):
    """Raised when the user cancels an in-progress update download."""


def current_version():
    """Read baked version.txt from bundled resources, falling back to FALLBACK_VERSION."""
    try:
        path = platform_ops.resource_dir() / "version.txt"
        if path.is_file():
            raw = path.read_text(encoding="utf-8-sig").strip().lstrip("vV")
            if raw:
                return raw
    except OSError:
        pass
    return FALLBACK_VERSION


def parse_version(text):
    """Parse version string into a comparable tuple where stable > prerelease."""
    cleaned = (text or "").strip()
    match = _VERSION_RE.match(cleaned)
    if not match:
        return ((), 0, cleaned.lower())
    nums = tuple(int(part) for part in match.group(1).split("."))
    while len(nums) < 3:
        nums = nums + (0,)
    suffix = (match.group(2) or "").strip().lower()
    is_stable = 1 if not suffix else 0
    return (nums, is_stable, suffix)


def is_newer(latest, current):
    """Return True iff latest version is strictly newer than current."""
    lv = parse_version(latest)
    cv = parse_version(current)
    if not lv[0] or not cv[0]:
        return False
    return lv > cv


def is_installed_edition():
    """Return True when running from an Inno Setup installed Ferry directory."""
    if not platform_ops.IS_WINDOWS or not getattr(sys, "frozen", False):
        return False
    return (Path(sys.executable).resolve().parent / "unins000.exe").is_file()


def _load_state():
    data = storage.read_json(STATE_FILE)
    return data if isinstance(data, dict) else {}


def _save_state(data):
    storage.save_json(STATE_FILE, data)


def auto_check_enabled():
    return bool(_load_state().get("auto_check", True))


def set_auto_check_enabled(enabled):
    state = _load_state()
    state["auto_check"] = bool(enabled)
    _save_state(state)
    return state["auto_check"]


def skipped_version():
    return str(_load_state().get("skipped_version") or "").strip()


def set_skipped_version(version):
    state = _load_state()
    state["skipped_version"] = (version or "").strip().lstrip("vV")
    _save_state(state)


def prompted_version():
    return str(_load_state().get("prompted_version") or "").strip()


def set_prompted_version(version):
    state = _load_state()
    state["prompted_version"] = (version or "").strip().lstrip("vV")
    _save_state(state)


def should_prompt_version(latest):
    """Return True once per newly discovered version (and again when an even newer version ships)."""
    ver = (latest or "").strip().lstrip("vV")
    if not ver or skipped_version() == ver:
        return False
    prev = prompted_version()
    return not prev or is_newer(ver, prev)


def should_auto_check(now=None):
    if not platform_ops.IS_WINDOWS or not auto_check_enabled():
        return False
    ts = time.time() if now is None else float(now)
    last = float(_load_state().get("last_check") or 0)
    return (ts - last) >= AUTO_INTERVAL_SECONDS


def _record_check(now=None):
    state = _load_state()
    state["last_check"] = int(time.time() if now is None else now)
    _save_state(state)


def _proxy_candidates():
    """Try Ferry's own local proxy first if active, then direct connection."""
    candidates = []
    try:
        if subscription.enabled() and not subscription.stopped():
            port = subscription.proxy_port()
            if port:
                proxy_url = f"http://127.0.0.1:{port}"
                candidates.append({"http": proxy_url, "https": proxy_url})
    except Exception:
        pass
    candidates.append({})
    return candidates


def _urlopen(url, timeout=15, headers=None):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")):
        raise UpdateError("仅允许通过 HTTPS 下载更新。")
    req_headers = {"User-Agent": f"Ferry/{current_version()}"}
    if headers:
        req_headers.update(headers)
    ctx = ssl.create_default_context()
    last_err = None
    for proxies in _proxy_candidates():
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(proxies),
            urllib.request.HTTPSHandler(context=ctx),
        )
        req = urllib.request.Request(url, headers=req_headers)
        try:
            return opener.open(req, timeout=timeout)
        except (urllib.error.URLError, OSError, TimeoutError) as err:
            last_err = err
    raise UpdateError(f"无法连接 GitHub 获取更新信息：{last_err}") from last_err


def parse_checksums(text):
    """Parse sha256sum output into {filename: lowercase_sha256}."""
    sums = {}
    for line in (text or "").splitlines():
        match = _SHA256_RE.match(line.strip())
        if match:
            digest, filename = match.groups()
            sums[os.path.basename(filename.strip())] = digest.lower()
    return sums


def format_release_notes(text):
    """Strip static installation boilerplate from release notes, keeping concise changelog lines."""
    cleaned = []
    for raw in (text or "").replace("\r\n", "\n").splitlines():
        stripped = raw.strip()
        if not stripped:
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
            continue
        if _BOILERPLATE_LINE_RE.match(stripped):
            continue
        cleaned.append(raw.rstrip())
    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    return "\n".join(cleaned).strip()


def check_for_update(current=None, record=True):
    """Query GitHub Latest Release and return structured update metadata."""
    cur = (current or current_version()).strip().lstrip("vV")
    with _urlopen(LATEST_API, timeout=15, headers={"Accept": "application/vnd.github+json"}) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if record:
        try:
            _record_check()
        except OSError:
            pass
    tag = str(payload.get("tag_name") or "").strip()
    latest = tag.lstrip("vV")
    if not latest:
        raise UpdateError("GitHub Release 未返回有效版本号。")
    assets = {
        str(a.get("name") or ""): a
        for a in (payload.get("assets") or [])
        if isinstance(a, dict)
    }
    setup_asset = assets.get(SETUP_ASSET) or {}
    checksum_asset = assets.get(CHECKSUM_ASSET) or {}
    return {
        "current": cur,
        "latest": latest,
        "tag": tag,
        "has_update": is_newer(latest, cur),
        "url": str(payload.get("html_url") or RELEASES_URL),
        "notes": format_release_notes(str(payload.get("body") or "")),
        "setup_url": str(setup_asset.get("browser_download_url") or ""),
        "setup_size": int(setup_asset.get("size") or 0),
        "checksum_url": str(checksum_asset.get("browser_download_url") or ""),
        "installed": is_installed_edition(),
        "checked_at": time.time(),
    }


def cleanup_old_update_dirs(keep_dir=None, base_dir=None):
    """Remove stale ferry-update-* temp directories from earlier updates, keeping keep_dir."""
    root = Path(base_dir) if base_dir else Path(tempfile.gettempdir())
    keep = Path(keep_dir).resolve() if keep_dir else None
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith("ferry-update-"):
            continue
        try:
            if keep is not None and entry.resolve() == keep:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            pass
    return removed


def download_and_verify(info, on_progress=None, cancel_event=None, dest_dir=None):
    """Download the Windows Setup EXE and verify its SHA-256 against SHA256SUMS.txt."""
    setup_url = info.get("setup_url") or ""
    checksum_url = info.get("checksum_url") or ""
    if not setup_url or not checksum_url:
        raise UpdateError("该版本未提供 Windows 安装包或 SHA-256 校验文件，请前往 Release 页面手动下载。")

    if on_progress:
        on_progress("正在获取校验文件…", 0, 0)
    with _urlopen(checksum_url, timeout=20) as resp:
        checksum_text = resp.read().decode("utf-8", errors="replace")
    sums = parse_checksums(checksum_text)
    expected = sums.get(SETUP_ASSET)
    if not expected:
        raise UpdateError(f"SHA256SUMS.txt 中缺少 {SETUP_ASSET} 的校验记录，已取消自动安装。")

    tag = re.sub(r"[^0-9A-Za-z._-]+", "_", str(info.get("tag") or info.get("latest") or "latest"))
    out_dir = Path(dest_dir) if dest_dir else (Path(tempfile.gettempdir()) / f"ferry-update-{tag}")
    if dest_dir is None:
        cleanup_old_update_dirs(keep_dir=out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    part_path = out_dir / f"{SETUP_ASSET}.part"
    final_path = out_dir / SETUP_ASSET

    hasher = hashlib.sha256()
    downloaded = 0
    total = int(info.get("setup_size") or 0)
    try:
        with _urlopen(setup_url, timeout=30) as resp, open(part_path, "wb") as handle:
            hdr_len = resp.headers.get("Content-Length")
            if hdr_len and hdr_len.isdigit():
                total = int(hdr_len)
            if on_progress:
                on_progress("正在下载安装包…", 0, total)
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise UpdateCancelled("已取消下载更新。")
                chunk = resp.read(65536)
                if not chunk:
                    break
                handle.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                if on_progress:
                    on_progress("正在下载安装包…", downloaded, total)
        if on_progress:
            on_progress("正在校验 SHA-256…", downloaded, total or downloaded)
        actual = hasher.hexdigest().lower()
        if actual != expected:
            raise UpdateError("安装包 SHA-256 校验未通过，文件可能损坏或被篡改，已拦截安装。")
        os.replace(part_path, final_path)
    except BaseException:
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final_path


def launch_installer(installer_path, silent=True):
    """Launch the verified Inno Setup installer detached from Ferry's Win32 Job Object."""
    if not platform_ops.IS_WINDOWS:
        raise UpdateError("自动安装仅支持 Windows 平台。")
    path = Path(installer_path)
    if not path.is_file():
        raise UpdateError("找不到已下载的安装程序。")
    args = [str(path)]
    if silent:
        args.extend(["/SP-", "/SILENT", "/CLOSEAPPLICATIONS", "/RELAUNCH=1"])
    flags = _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP | _CREATE_BREAKAWAY_FROM_JOB
    try:
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except OSError:
        # Fallback without breakaway flag if parent job policy forbids breakaway.
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,
        )
