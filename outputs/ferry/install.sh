#!/bin/sh
set -eu
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

# Preflight dependency checks with actionable remediation instructions.
missing_pkgs=""
if [ ! -x /usr/bin/python3 ]; then
    missing_pkgs="$missing_pkgs python3"
else
    /usr/bin/python3 -c "import yaml" >/dev/null 2>&1 || missing_pkgs="$missing_pkgs python3-yaml"
    /usr/bin/python3 -c "import gi; gi.require_version('Gtk', '3.0'); from gi.repository import Gtk" >/dev/null 2>&1 || missing_pkgs="$missing_pkgs python3-gi gir1.2-gtk-3.0"
fi
command -v curl >/dev/null 2>&1 || missing_pkgs="$missing_pkgs curl"
command -v ss >/dev/null 2>&1 || missing_pkgs="$missing_pkgs iproute2"
command -v ip >/dev/null 2>&1 || missing_pkgs="$missing_pkgs iproute2"
if [ -n "$missing_pkgs" ]; then
    dedup=$(printf '%s\n' $missing_pkgs | awk '!seen[$0]++' | tr '\n' ' ')
    printf '缺少运行 Ferry 所需的系统依赖：%s\n' "$dedup" >&2
    printf 'Ubuntu / Debian 可先执行：\n  sudo apt update && sudo apt install -y %sgir1.2-ayatanaappindicator3-0.1\n' "$dedup" >&2
    exit 1
fi
if ! /usr/bin/python3 -c "import gi; gi.require_version('AyatanaAppIndicator3', '0.1')" >/dev/null 2>&1 \
        && ! /usr/bin/python3 -c "import gi; gi.require_version('AppIndicator3', '0.1')" >/dev/null 2>&1; then
    printf '提示：未检测到系统托盘组件（gir1.2-ayatanaappindicator3-0.1），Ferry 仍可正常运行，但关闭窗口将直接退出。\n' >&2
fi

app="$HOME/.local/share/ferry"
legacy_app="$HOME/.local/share/gemini-route"
bin="$HOME/.local/bin"
units="$HOME/.config/systemd/user"
state_base="${XDG_STATE_HOME:-$HOME/.local/state}"
state="$state_base/ferry"
legacy_state="$state_base/gemini-route"
first_install=true
if [ -f "$app/route_tool.py" ] || [ -f "$legacy_app/route_tool.py" ]; then first_install=false; fi

# Verify the bundled ELF binaries and rule sets before changing an existing installation.
(cd "$src/runtime" && sha256sum -c SHA256SUMS) >&2
(cd "$src/rules" && sha256sum -c SHA256SUMS) >&2
"$src/runtime/mihomo" -v >/dev/null
"$src/runtime/sing-box" version >/dev/null

# Record whether the legacy proxy unit was running before stopping and migrating it.
legacy_proxy_active=false
if systemctl --user is-active --quiet gemini-route-proxy.service 2>/dev/null \
        || systemctl --user is-enabled --quiet gemini-route-proxy.service 2>/dev/null; then
    legacy_proxy_active=true
fi

# Stop and remove legacy gemini-route user units so they cannot conflict with Ferry.
legacy_units="gemini-route.path gemini-route.timer gemini-route.service gemini-route-scheduled.service gemini-route-watch.service gemini-route-dial.service gemini-route-proxy.service gemini-route-connections.service gemini-route-desktop-guard.service gemini-route-desktop-watch.service gemini-route-launcher-sync.path gemini-route-launcher-sync.service"
for unit in $legacy_units; do
    if [ -f "$units/$unit" ]; then
        systemctl --user disable --now "$unit" >/dev/null 2>&1 || true
        rm -f "$units/$unit"
    fi
done

# Migrate legacy ~/.local/state/gemini-route data into ~/.local/state/ferry once.
if [ -d "$legacy_state" ] && [ ! -e "$state" ]; then
    install -d -m 700 "$state_base"
    cp -a "$legacy_state" "$state"
    chmod 700 "$state"
fi

install -d "$app" "$bin" "$units" "$app/runtime"
for core in mihomo sing-box qr-decode; do
    core_tmp=$(mktemp "$app/runtime/.$core.XXXXXX")
    trap 'rm -f "$core_tmp"' EXIT
    install -m 755 "$src/runtime/$core" "$core_tmp"
    mv -f "$core_tmp" "$app/runtime/$core"
done
install -m 644 "$src/runtime/LICENSE" "$src/runtime/LICENSE-sing-box" "$src/runtime/LICENSE-quirc" "$src/runtime/SHA256SUMS" "$src/runtime/来源.md" "$app/runtime/"
for module in route_tool.py storage.py core_recovery.py cli.py power.py control.py probe.py ranking.py targets.py window.py ui_widgets.py window_actions.py tray.py detail_view.py appearance.py management_view.py home_view.py settings_view.py claude_checks.py browser_check.py coffee_check.py model_faults.py subscription.py subscription_parser.py desktop_routes.py desktop_client.py system_proxy.py qr_import.py singbox.py core_runtime.py pool_faults.py connections_view.py connection_history.py subscription_stats.py subscription_stats_view.py platform_ops.py win_proxy.py win_supervisor.py win_updater.py linux_updater.py ferry_win.py qt_theme.py qt_widgets.py qt_views.py qt_app.py; do
    install -m 644 "$src/$module" "$app/$module"
done
install -m 644 "$src/theme.css" "$src/使用说明.md" "$app/"
if [ -f "$src/version.txt" ]; then
    install -m 644 "$src/version.txt" "$app/version.txt"
fi
if [ -f "$src/uninstall.sh" ]; then
    install -m 755 "$src/uninstall.sh" "$app/uninstall.sh"
fi
install -d "$app/rules"
install -m 644 "$src"/rules/* "$app/rules/"
install -d "$app/brand"
install -m 644 "$src"/brand/* "$app/brand/"
chmod 755 "$app/route_tool.py"
ln -sfn "$app/route_tool.py" "$bin/ferry"
ln -sfn "$app/route_tool.py" "$bin/ai-route"
ln -sfn "$app/route_tool.py" "$bin/gemini-route"
install -m 644 "$src/ferry.service" "$src/ferry-scheduled.service" "$src/ferry-watch.service" "$src/ferry-dial.service" "$src/ferry-proxy.service" "$src/ferry-connections.service" "$src/ferry-desktop-guard.service" "$src/ferry-desktop-watch.service" "$src/ferry-launcher-sync.service" "$src/ferry-launcher-sync.path" "$src/ferry.timer" "$src/ferry.path" "$units/"
/usr/bin/python3 - "$units" <<'PYCONFIG'
import os
import sys
from pathlib import Path

units = Path(sys.argv[1])
for name in ("ferry.path", "ferry-launcher-sync.path"):
    path = units / name
    text = path.read_text()
    for key, default in (("XDG_STATE_HOME", "%h/.local/state"), ("XDG_DATA_HOME", "%h/.local/share")):
        if os.environ.get(key):
            text = text.replace(default, str(Path(os.environ[key]).resolve()).replace("%", "%%"))
    if name == "ferry-launcher-sync.path" and os.environ.get("XDG_DATA_DIRS"):
        extra = [Path(root) / "applications" for root in os.environ["XDG_DATA_DIRS"].split(":")
                 if root and Path(root).is_absolute() and root not in ("/usr/share", "/usr/local/share")]
        text = text.replace("[Install]", "".join("PathChanged=" + str(d).replace("%", "%%") + "\n"
                                                 for d in extra) + "[Install]")
    path.write_text(text)
PYCONFIG
"$src/install-desktop.sh"
/usr/bin/python3 -B - "$app" "$first_install" "$legacy_proxy_active" <<'PYPOWER'
import subprocess
import sys
sys.path.insert(0, sys.argv[1])
import subscription
if not subscription.power_settings():
    if subscription.enabled():
        previously_on = (sys.argv[3] == "true" or any(
            subprocess.run(["systemctl", "--user", check, "--quiet", subscription.UNIT]).returncode == 0
            for check in ("is-active", "is-enabled")))
    else:
        previously_on = sys.argv[2] != "true" and subscription.control.verge_configured()
    subscription.write_private("power.json", {"enabled": previously_on})
PYPOWER
systemctl --user daemon-reload
systemctl --user enable --now ferry-launcher-sync.path
systemctl --user start ferry-launcher-sync.service
if [ -f "$legacy_app/route_tool.py" ] && [ "$legacy_app" != "$app" ]; then
    rm -rf "$legacy_app"
fi
if /usr/bin/python3 -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import subscription;sys.exit(0 if subscription.stopped() else 1)' "$app"; then
    systemctl --user disable --now ferry.path ferry.timer ferry-proxy.service
    printf '%s\n' '已安装「Ferry」。打开后点击「启动代理」即可运行。'
    exit 0
fi
if [ "$legacy_proxy_active" = "true" ] || [ ! -f "$state/subscription/port.json" ]; then
    systemctl --user enable --now ferry-proxy.service
    systemctl --user try-restart ferry-proxy.service
fi
if systemctl --user is-active --quiet ferry-proxy.service; then
    systemctl --user restart ferry-connections.service ferry-desktop-watch.service
fi
systemctl --user enable --now ferry.path
if /usr/bin/python3 -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import route_tool;sys.exit(0 if route_tool.read_json("schedule.json").get("enabled", True) else 1)' "$app"; then
    systemctl --user enable --now ferry.timer
    systemctl --user try-restart --no-block ferry-watch.service ferry-dial.service
else
    systemctl --user disable --now ferry.timer
fi
printf '%s\n' '已安装「Ferry」。'
