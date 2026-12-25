"""Linux auto-update checker and SHA-256 verified user-space upgrader."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

import platform_ops
import win_updater
from win_updater import (
    AUTO_INTERVAL_SECONDS,
    CACHE_FRESH_SECONDS,
    CHECKSUM_ASSET,
    LATEST_API,
    RELEASES_URL,
    UpdateCancelled,
    UpdateError,
    auto_check_enabled,
    cleanup_old_update_dirs,
    current_version,
    format_release_notes,
    is_newer,
    parse_checksums,
    parse_version,
    prompted_version,
    set_auto_check_enabled,
    set_prompted_version,
    set_skipped_version,
    should_prompt_version,
    skipped_version,
)

TARBALL_ASSET = "ferry-linux-x86_64.tar.gz"
DEB_ASSET = "ferry-linux-x86_64.deb"


def is_deb_managed():
    """Return True when Ferry is installed system-wide (e.g. via .deb under /usr)."""
    if platform_ops.IS_WINDOWS:
        return False
    try:
        resolved = Path(__file__).resolve()
    except OSError:
        return False
    return str(resolved).startswith(("/usr/", "/opt/"))


def should_auto_check(now=None):
    if platform_ops.IS_WINDOWS or os.environ.get("FERRY_NO_AUTO_UPDATE"):
        return False
    if not auto_check_enabled():
        return False
    ts = time.time() if now is None else float(now)
    last = float(win_updater._load_state().get("last_check") or 0)
    return (ts - last) >= AUTO_INTERVAL_SECONDS


def check_for_update(current=None, record=True):
    """Query GitHub Latest Release and return structured Linux update metadata."""
    cur = (current or current_version()).strip().lstrip("vV")
    with win_updater._urlopen(LATEST_API, timeout=15, headers={"Accept": "application/vnd.github+json"}) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if record:
        try:
            win_updater._record_check()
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
    tar_asset = assets.get(TARBALL_ASSET) or {}
    deb_asset = assets.get(DEB_ASSET) or {}
    checksum_asset = assets.get(CHECKSUM_ASSET) or {}
    tar_url = str(tar_asset.get("browser_download_url") or "")
    deb_url = str(deb_asset.get("browser_download_url") or "")
    checksum_url = str(checksum_asset.get("browser_download_url") or "")
    deb_managed = is_deb_managed()
    can_self_update = bool((deb_url if deb_managed else tar_url) and checksum_url)
    return {
        "current": cur,
        "latest": latest,
        "tag": tag,
        "has_update": is_newer(latest, cur),
        "url": str(payload.get("html_url") or RELEASES_URL),
        "notes": format_release_notes(str(payload.get("body") or "")),
        "tarball_url": tar_url,
        "tarball_size": int(tar_asset.get("size") or 0),
        "deb_url": deb_url,
        "deb_size": int(deb_asset.get("size") or 0),
        "checksum_url": checksum_url,
        "deb_managed": deb_managed,
        "can_self_update": can_self_update,
        "checked_at": time.time(),
    }


def download_and_verify(info, on_progress=None, cancel_event=None, dest_dir=None):
    """Download the matching Linux release asset (.deb or .tar.gz) and verify its SHA-256."""
    use_deb = bool(info.get("deb_managed"))
    asset_name = DEB_ASSET if use_deb else TARBALL_ASSET
    asset_url = (info.get("deb_url") if use_deb else info.get("tarball_url")) or ""
    asset_size = int((info.get("deb_size") if use_deb else info.get("tarball_size")) or 0)
    checksum_url = info.get("checksum_url") or ""
    if not asset_url or not checksum_url:
        raise UpdateError(f"该版本未提供 {asset_name} 或 SHA-256 校验文件，请前往 Release 页面手动下载。")

    if on_progress:
        on_progress("正在获取校验文件…", 0, 0)
    with win_updater._urlopen(checksum_url, timeout=20) as resp:
        checksum_text = resp.read().decode("utf-8", errors="replace")
    sums = parse_checksums(checksum_text)
    expected = sums.get(asset_name)
    if not expected:
        raise UpdateError(f"SHA256SUMS.txt 中缺少 {asset_name} 的校验记录，已取消自动升级。")

    tag = re.sub(r"[^0-9A-Za-z._-]+", "_", str(info.get("tag") or info.get("latest") or "latest"))
    out_dir = Path(dest_dir) if dest_dir else (Path(tempfile.gettempdir()) / f"ferry-update-{tag}")
    if dest_dir is None:
        cleanup_old_update_dirs(keep_dir=out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if use_deb:
        try:
            os.chmod(out_dir, 0o755)
        except OSError:
            pass
    part_path = out_dir / f"{asset_name}.part"
    final_path = out_dir / asset_name

    hasher = hashlib.sha256()
    downloaded = 0
    total = asset_size
    try:
        with win_updater._urlopen(asset_url, timeout=30) as resp, open(part_path, "wb") as handle:
            hdr_len = resp.headers.get("Content-Length")
            if hdr_len and hdr_len.isdigit():
                total = int(hdr_len)
            if on_progress:
                on_progress("正在下载更新包…", 0, total)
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
                    on_progress("正在下载更新包…", downloaded, total)
        if on_progress:
            on_progress("正在校验 SHA-256…", downloaded, total or downloaded)
        actual = hasher.hexdigest().lower()
        if actual != expected:
            raise UpdateError("更新包 SHA-256 校验未通过，文件可能损坏或被篡改，已拦截安装。")
        if use_deb:
            try:
                os.chmod(part_path, 0o644)
            except OSError:
                pass
        os.replace(part_path, final_path)
    except BaseException:
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final_path


def safe_extract_tarball(archive_path, dest_dir):
    """Extract tar.gz into dest_dir while rejecting path traversal or escaping links."""
    root = Path(dest_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            name = member.name
            if not name or name.startswith("/") or ".." in Path(name).parts:
                raise UpdateError(f"更新包包含不安全路径：{name}")
            target = (root / name).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                raise UpdateError(f"更新包路径越界：{name}") from None
            if member.issym() or member.islnk():
                link_target = (target.parent / member.linkname).resolve() if not os.path.isabs(member.linkname) else Path(member.linkname).resolve()
                try:
                    link_target.relative_to(root)
                except ValueError:
                    raise UpdateError(f"更新包包含越界链接：{name}") from None
        tf.extractall(root)
    installers = sorted(root.glob("*/install.sh"))
    if not installers and (root / "install.sh").is_file():
        installers = [root / "install.sh"]
    if not installers:
        raise UpdateError("更新包中未找到 install.sh，无法自动升级。")
    return installers[0]


def apply_tarball_update(archive_path, on_progress=None):
    """Extract verified tar.gz and run its install.sh to upgrade ~/.local/share/ferry."""
    if platform_ops.IS_WINDOWS:
        raise UpdateError("仅支持 Linux 平台执行 tar.gz 升级。")
    if is_deb_managed():
        raise UpdateError("当前为 .deb 系统安装版，请下载新 .deb 包使用 apt 升级。")
    staging = Path(tempfile.mkdtemp(prefix="ferry-stage-"))
    try:
        if on_progress:
            on_progress("正在解压更新包…", 0, 0)
        installer = safe_extract_tarball(archive_path, staging)
        if on_progress:
            on_progress("正在安装新版本…", 0, 0)
        result = subprocess.run(
            ["/bin/sh", str(installer)],
            cwd=str(installer.parent),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else f"退出码 {result.returncode}"
            raise UpdateError(f"安装脚本执行失败：{tail}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return True


def apply_deb_update(deb_path, on_progress=None):
    """Install a SHA-256 verified .deb via polkit pkexec (or sudo in TTY) and reload user units."""
    if platform_ops.IS_WINDOWS:
        raise UpdateError("仅支持 Linux 平台执行 .deb 升级。")
    path = Path(deb_path).resolve()
    if not path.is_file() or path.suffix != ".deb":
        raise UpdateError("找不到已校验的 .deb 安装包。")
    apt_bin = shutil.which("apt-get") or "/usr/bin/apt-get"
    pkexec = shutil.which("pkexec")
    sudo = shutil.which("sudo")
    if os.geteuid() == 0:
        cmd = [apt_bin, "install", "-y", str(path)]
    elif pkexec:
        cmd = [pkexec, apt_bin, "install", "-y", str(path)]
    elif sudo and sys.stdin.isatty():
        cmd = [sudo, apt_bin, "install", "-y", str(path)]
    else:
        raise UpdateError("未找到 pkexec 提权工具，请手动执行 `sudo apt install " + str(path) + "`。")
    if on_progress:
        on_progress("等待系统授权并安装 .deb…", 0, 0)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if result.returncode in (126, 127) and pkexec and cmd[0] == pkexec:
        raise UpdateCancelled("已取消管理员授权。")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else f"退出码 {result.returncode}"
        raise UpdateError(f".deb 安装失败：{tail}")
    for args in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "ferry-launcher-sync.path"],
        ["systemctl", "--user", "start", "ferry-launcher-sync.service"],
        ["systemctl", "--user", "try-restart", "ferry-proxy.service", "ferry-watch.service", "ferry-dial.service"],
    ):
        try:
            subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    return True


def apply_update(info, archive_path, on_progress=None):
    """Dispatch upgrade to .deb installer or user-space tar.gz installer."""
    if info.get("deb_managed"):
        return apply_deb_update(archive_path, on_progress=on_progress)
    return apply_tarball_update(archive_path, on_progress=on_progress)


def relaunch_gui():
    """Spawn the updated Ferry GUI in a fresh detached process."""
    cmd = shutil.which("ferry")
    if cmd:
        args = [cmd, "gui"]
    else:
        entry = Path.home() / ".local/share/ferry/route_tool.py"
        args = [sys.executable, str(entry if entry.is_file() else Path(__file__).with_name("route_tool.py")), "gui"]
    subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
