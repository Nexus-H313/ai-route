#!/bin/sh
set -eu
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
app="$HOME/.local/share/gemini-route"
bin="$HOME/.local/bin"
units="$HOME/.config/systemd/user"
first_install=true
if [ -f "$app/route_tool.py" ]; then first_install=false; fi
# Verify the bundled ELF before changing an existing installation.
(cd "$src/runtime" && sha256sum -c SHA256SUMS) >&2
(cd "$src/rules" && sha256sum -c SHA256SUMS) >&2
"$src/runtime/mihomo" -v >/dev/null
"$src/runtime/sing-box" version >/dev/null
install -d "$app" "$bin" "$units" "$app/runtime"
for core in mihomo sing-box qr-decode; do
    core_tmp=$(mktemp "$app/runtime/.$core.XXXXXX")
    trap 'rm -f "$core_tmp"' EXIT
    install -m 755 "$src/runtime/$core" "$core_tmp"
    mv -f "$core_tmp" "$app/runtime/$core"
done
install -m 644 "$src/runtime/LICENSE" "$src/runtime/LICENSE-sing-box" "$src/runtime/LICENSE-quirc" "$src/runtime/SHA256SUMS" "$src/runtime/来源.md" "$app/runtime/"
for module in route_tool.py storage.py core_recovery.py cli.py power.py control.py probe.py ranking.py targets.py window.py ui_widgets.py window_actions.py tray.py detail_view.py appearance.py management_view.py home_view.py settings_view.py claude_checks.py browser_check.py coffee_check.py model_faults.py subscription.py subscription_parser.py desktop_routes.py desktop_client.py system_proxy.py qr_import.py singbox.py core_runtime.py pool_faults.py connections_view.py connection_history.py subscription_stats.py subscription_stats_view.py; do
    install -m 644 "$src/$module" "$app/$module"
done
install -m 644 "$src/theme.css" "$src/使用说明.md" "$app/"
install -d "$app/rules"
install -m 644 "$src"/rules/* "$app/rules/"
install -d "$app/brand"
install -m 644 "$src"/brand/* "$app/brand/"
chmod 755 "$app/route_tool.py"
ln -sfn "$app/route_tool.py" "$bin/gemini-route"
ln -sfn "$app/route_tool.py" "$bin/ai-route"
install -m 644 "$src/gemini-route.service" "$src/gemini-route-scheduled.service" "$src/gemini-route-watch.service" "$src/gemini-route-dial.service" "$src/gemini-route-proxy.service" "$src/gemini-route-connections.service" "$src/gemini-route-desktop-guard.service" "$src/gemini-route-desktop-watch.service" "$src/gemini-route-launcher-sync.service" "$src/gemini-route-launcher-sync.path" "$src/gemini-route.timer" "$src/gemini-route.path" "$units/"
/usr/bin/python3 - "$units" <<'PYCONFIG'
import os
import sys
from pathlib import Path

units = Path(sys.argv[1])
for name in ("gemini-route.path", "gemini-route-launcher-sync.path"):
    path = units / name
    text = path.read_text()
    for key, default in (("XDG_STATE_HOME", "%h/.local/state"), ("XDG_DATA_HOME", "%h/.local/share")):
        if os.environ.get(key):
            text = text.replace(default, str(Path(os.environ[key]).resolve()).replace("%", "%%"))
    if name == "gemini-route-launcher-sync.path" and os.environ.get("XDG_DATA_DIRS"):
        extra = [Path(root) / "applications" for root in os.environ["XDG_DATA_DIRS"].split(":")
                 if root and Path(root).is_absolute() and root not in ("/usr/share", "/usr/local/share")]
        text = text.replace("[Install]", "".join("PathChanged=" + str(d).replace("%", "%%") + "\n"
                                                 for d in extra) + "[Install]")
    path.write_text(text)
PYCONFIG
"$src/install-desktop.sh"
/usr/bin/python3 -B - "$app" "$first_install" <<'PYPOWER'
import subprocess
import sys
sys.path.insert(0, sys.argv[1])
import subscription
if not subscription.power_settings():
    if subscription.enabled():
        previously_on = any(subprocess.run(["systemctl", "--user", check, "--quiet", subscription.UNIT]).returncode == 0
                            for check in ("is-active", "is-enabled"))
    else:
        previously_on = sys.argv[2] != "true" and subscription.control.verge_configured()
    subscription.write_private("power.json", {"enabled": previously_on})
PYPOWER
systemctl --user daemon-reload
systemctl --user enable --now gemini-route-launcher-sync.path
systemctl --user start gemini-route-launcher-sync.service
if /usr/bin/python3 -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import subscription;sys.exit(0 if subscription.stopped() else 1)' "$app"; then
    systemctl --user disable --now gemini-route.path gemini-route.timer gemini-route-proxy.service
    printf '%s\n' '已安装「Ferry」。打开后点击「启动代理」即可运行。'
    exit 0
fi
if [ ! -f "${XDG_STATE_HOME:-$HOME/.local/state}/gemini-route/subscription/port.json" ]; then
    systemctl --user try-restart gemini-route-proxy.service
fi
if systemctl --user is-active --quiet gemini-route-proxy.service; then
    systemctl --user restart gemini-route-connections.service gemini-route-desktop-watch.service
fi
systemctl --user enable --now gemini-route.path
if /usr/bin/python3 -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import route_tool;sys.exit(0 if route_tool.read_json("schedule.json").get("enabled", True) else 1)' "$app"; then
    systemctl --user enable --now gemini-route.timer
    systemctl --user try-restart --no-block gemini-route-watch.service gemini-route-dial.service
else
    systemctl --user disable --now gemini-route.timer
fi
printf '%s\n' '已安装「Ferry」。'
