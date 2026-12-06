#!/bin/sh
# Cleanly uninstall Ferry's user-space installation, systemd units, proxy settings, and shortcuts.
# Pass --purge to also remove saved subscriptions, history and statistics under ~/.local/state/ferry.
set -eu

purge=false
for arg in "$@"; do
    case "$arg" in
        --purge) purge=true ;;
        -h|--help)
            printf '用法: %s [--purge]\n' "$0"
            printf '  默认卸载程序、用户级 systemd 服务、桌面图标并恢复系统代理直连（保留订阅与统计数据）。\n'
            printf '  --purge  同时删除状态目录（默认 ~/.local/state/ferry）。\n'
            exit 0
            ;;
        *)
            printf '未知参数: %s（使用 --help 查看用法）\n' "$arg" >&2
            exit 2
            ;;
    esac
done

app="$HOME/.local/share/ferry"
bin="$HOME/.local/bin"
units="$HOME/.config/systemd/user"
data="${XDG_DATA_HOME:-$HOME/.local/share}"
launchers="$data/applications"
theme="$data/icons/hicolor"
state_base="${XDG_STATE_HOME:-$HOME/.local/state}"
state="$state_base/ferry"
app_id="local.ferry.App"

# 1. Restore desktop system proxy & Antigravity launcher wrappers before removing files.
if [ -f "$app/route_tool.py" ] && [ -x /usr/bin/python3 ]; then
    /usr/bin/python3 -B - "$app" <<'PYCLEAN' >/dev/null 2>&1 || true
import sys
sys.path.insert(0, sys.argv[1])
try:
    import system_proxy
    system_proxy.direct(force=True)
except Exception:
    pass
try:
    import desktop_client
    desktop_client.sync_launcher(False)
except Exception:
    pass
PYCLEAN
fi

# 2. Stop, disable and remove all user-level systemd units owned by Ferry.
ferry_units="ferry.path ferry.timer ferry.service ferry-scheduled.service ferry-watch.service ferry-dial.service ferry-proxy.service ferry-connections.service ferry-desktop-guard.service ferry-desktop-watch.service ferry-launcher-sync.path ferry-launcher-sync.service"
legacy_units="gemini-route.path gemini-route.timer gemini-route.service gemini-route-scheduled.service gemini-route-watch.service gemini-route-dial.service gemini-route-proxy.service gemini-route-connections.service gemini-route-desktop-guard.service gemini-route-desktop-watch.service gemini-route-launcher-sync.path gemini-route-launcher-sync.service"
for unit in $ferry_units $legacy_units; do
    if [ -f "$units/$unit" ]; then
        systemctl --user disable --now "$unit" >/dev/null 2>&1 || true
        rm -f "$units/$unit"
    fi
done
systemctl --user daemon-reload >/dev/null 2>&1 || true

# 3. Remove CLI symlinks owned by Ferry.
for name in ferry ai-route gemini-route; do
    link="$bin/$name"
    if [ -L "$link" ]; then
        target=$(readlink "$link" 2>/dev/null || true)
        case "$target" in
            "$app/"*|*"/ferry/route_tool.py"|*"/gemini-route/route_tool.py")
                rm -f "$link"
                ;;
        esac
    fi
done

# 4. Remove desktop launchers and icons.
rm -f "$launchers/$app_id.desktop" \
      "$launchers/local.gemini.RouteMonitor.desktop" \
      "$launchers/gemini-route.desktop" \
      "$theme/512x512/apps/$app_id.png" \
      "$theme/scalable/apps/$app_id.svg"
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [ -d "$theme" ]; then
    gtk-update-icon-cache -q -f -t "$theme" >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1 && [ -d "$launchers" ]; then
    update-desktop-database "$launchers" >/dev/null 2>&1 || true
fi

# 5. Remove installed application files.
if [ -d "$app" ]; then
    rm -rf "$app"
fi

# 6. Optionally purge state directory.
if [ "$purge" = true ]; then
    rm -rf "$state"
    printf '%s\n' "已完全卸载「Ferry」，并已清空状态目录：$state"
else
    printf '%s\n' "已卸载「Ferry」（系统代理与后台服务已清理）。订阅与统计数据保留在：$state（如需彻底删除请运行 uninstall.sh --purge）。"
fi
