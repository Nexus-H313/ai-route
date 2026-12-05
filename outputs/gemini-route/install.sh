#!/bin/sh
set -eu
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
app="$HOME/.local/share/gemini-route"
bin="$HOME/.local/bin"
units="$HOME/.config/systemd/user"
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
for module in route_tool.py control.py probe.py ranking.py targets.py window.py detail_view.py appearance.py management_view.py home_view.py settings_view.py claude_checks.py browser_check.py coffee_check.py model_faults.py subscription.py desktop_routes.py desktop_client.py system_proxy.py qr_import.py singbox.py core_runtime.py pool_faults.py connections_view.py connection_history.py subscription_stats.py subscription_stats_view.py; do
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
install -m 644 "$src/gemini-route.service" "$src/gemini-route-scheduled.service" "$src/gemini-route-watch.service" "$src/gemini-route-dial.service" "$src/gemini-route-proxy.service" "$src/gemini-route-connections.service" "$src/gemini-route-desktop-guard.service" "$src/gemini-route-launcher-sync.service" "$src/gemini-route-launcher-sync.path" "$src/gemini-route.timer" "$src/gemini-route.path" "$units/"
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
systemctl --user daemon-reload
if [ ! -f "${XDG_STATE_HOME:-$HOME/.local/state}/gemini-route/subscription/port.json" ]; then
    systemctl --user try-restart gemini-route-proxy.service
fi
if systemctl --user is-active --quiet gemini-route-proxy.service; then
    systemctl --user restart gemini-route-connections.service
fi
systemctl --user enable --now gemini-route.path gemini-route-launcher-sync.path
systemctl --user start gemini-route-launcher-sync.service
if /usr/bin/python3 -B -c 'import sys;sys.path.insert(0,sys.argv[1]);import route_tool;sys.exit(0 if route_tool.read_json("schedule.json").get("enabled", True) else 1)' "$app"; then
    systemctl --user enable --now gemini-route.timer
    systemctl --user try-restart --no-block gemini-route-watch.service gemini-route-dial.service
else
    systemctl --user disable --now gemini-route.timer
fi
printf '%s\n' '已安装「AI 线路优选」。'
