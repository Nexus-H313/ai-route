#!/bin/sh
# Install the Linux app icon and launcher together so menu and dock resolve the same mark.
set -eu
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
app="$HOME/.local/share/gemini-route"
data="${XDG_DATA_HOME:-$HOME/.local/share}"
launchers="$data/applications"
theme="$data/icons/hicolor"
app_id=local.gemini.RouteMonitor
install -d "$app" "$launchers" "$theme/512x512/apps" "$theme/scalable/apps"
install -m 644 "$src/ai-route.png" "$src/ai-route.svg" "$app/"
install -m 644 "$src/ai-route.png" "$theme/512x512/apps/$app_id.png"
install -m 644 "$src/ai-route.svg" "$theme/scalable/apps/$app_id.svg"

write_entry() {
    path=$1
    extra=$2
    tmp=$(mktemp "$launchers/.ai-route.XXXXXX")
    cat > "$tmp" <<EOF
[Desktop Entry]
Type=Application
Name=Ferry
GenericName=AI 代理选线工具
Comment=选择 AI 服务并比较代理线路
Exec=/usr/bin/python3 "$app/route_tool.py" gui
Icon=$app_id
Terminal=false
Categories=Network;
Keywords=渡;相位;Xiangwei;ai-route;AI 线路优选;Gemini 线路优选;Gemini;Antigravity;GPT;ChatGPT;Codex;Claude;Clash;线路;节点;代理;
StartupNotify=false
$extra
EOF
    chmod 644 "$tmp"
    mv -f "$tmp" "$path"
    if command -v desktop-file-validate >/dev/null; then desktop-file-validate "$path"; fi
}
write_entry "$launchers/$app_id.desktop" "StartupWMClass=$app_id"
# Existing launch commands and pinned shortcuts may still use this older desktop ID.
write_entry "$launchers/gemini-route.desktop" 'NoDisplay=true'
if command -v gtk-update-icon-cache >/dev/null; then gtk-update-icon-cache -q -f -t "$theme"; fi
if command -v update-desktop-database >/dev/null; then update-desktop-database "$launchers"; fi
