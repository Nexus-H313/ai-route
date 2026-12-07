#!/bin/sh
# Build a Debian/Ubuntu amd64 .deb package for Ferry from outputs/ferry.
set -eu

if [ "$#" -lt 2 ]; then
    printf 'Usage: %s <version> <output.deb>\n' "$0" >&2
    exit 2
fi

raw_ver="$1"
out_deb="$2"
# Debian package versions must start with a digit and use ~ instead of - for prerelease sorting if needed.
deb_ver=$(printf '%s' "$raw_ver" | sed 's/^v//; s/[^0-9A-Za-z.+~-]/-/g')
case "$deb_ver" in
    [0-9]*) ;;
    *) deb_ver="0.0.0-$deb_ver" ;;
esac

repo=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
src="$repo/outputs/ferry"

if [ ! -x "$src/runtime/mihomo" ] || [ ! -x "$src/runtime/sing-box" ]; then
    printf 'Missing bundled Linux binaries in %s/runtime/\n' "$src" >&2
    exit 1
fi
if [ ! -f "$src/network/mark.bpf.o" ]; then
    printf 'Missing compiled BPF object %s/network/mark.bpf.o\n' "$src" >&2
    exit 1
fi

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

app="$stage/usr/lib/ferry"
install -d "$stage/DEBIAN" \
           "$app/runtime" "$app/rules" "$app/brand" \
           "$stage/usr/bin" \
           "$stage/usr/lib/systemd/user" \
           "$stage/usr/share/applications" \
           "$stage/usr/share/icons/hicolor/512x512/apps" \
           "$stage/usr/share/icons/hicolor/scalable/apps"

# Copy Python modules and assets
for f in "$src"/*.py; do
    install -m 644 "$f" "$app/"
done
install -d "$app/network"
install -m 644 "$src/network/"*.py "$src/network/"*.c "$src/network/"*.o "$src/network/"*.service "$app/network/"
install -m 755 "$src/network/install.sh" "$app/network/"
chmod 755 "$app/route_tool.py"
install -m 644 "$src/theme.css" "$src/使用说明.md" "$src/ferry.png" "$src/ferry.svg" "$app/"
printf '%s\n' "${raw_ver#v}" > "$app/version.txt"
chmod 644 "$app/version.txt"

# Copy bundled runtime binaries & rule sets
for core in mihomo sing-box qr-decode; do
    install -m 755 "$src/runtime/$core" "$app/runtime/$core"
done
install -m 644 "$src/runtime/LICENSE" "$src/runtime/LICENSE-sing-box" "$src/runtime/LICENSE-quirc" \
               "$src/runtime/SHA256SUMS" "$src/runtime/来源.md" "$app/runtime/"
install -m 644 "$src"/rules/* "$app/rules/"
install -m 644 "$src"/brand/* "$app/brand/"

# CLI symlinks in /usr/bin
ln -s ../lib/ferry/route_tool.py "$stage/usr/bin/ferry"
ln -s ../lib/ferry/route_tool.py "$stage/usr/bin/ai-route"
ln -s ../lib/ferry/route_tool.py "$stage/usr/bin/gemini-route"

# User-level systemd units rewritten to /usr/lib/ferry/
for unit in "$src"/ferry*.service "$src"/ferry*.path "$src"/ferry*.timer; do
    base=$(basename "$unit")
    sed 's|%h/\.local/share/ferry/|/usr/lib/ferry/|g' "$unit" > "$stage/usr/lib/systemd/user/$base"
    chmod 644 "$stage/usr/lib/systemd/user/$base"
done
# Enable launcher-sync path unit globally for all desktop users (Debian systemd user preset).
install -d "$stage/usr/lib/systemd/user/default.target.wants"
ln -s ../ferry-launcher-sync.path "$stage/usr/lib/systemd/user/default.target.wants/ferry-launcher-sync.path"

# Desktop entry & icons
app_id="local.ferry.App"
install -m 644 "$src/ferry.png" "$stage/usr/share/icons/hicolor/512x512/apps/$app_id.png"
install -m 644 "$src/ferry.svg" "$stage/usr/share/icons/hicolor/scalable/apps/$app_id.svg"
cat > "$stage/usr/share/applications/$app_id.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Ferry
GenericName=AI 代理选线工具
Comment=选择 AI 服务并比较代理线路
Exec=/usr/bin/ferry gui
Icon=local.ferry.App
Terminal=false
Categories=Network;
Keywords=Ferry;渡;相位;Xiangwei;ai-route;AI 线路优选;Gemini 线路优选;Gemini;Antigravity;GPT;ChatGPT;Codex;Claude;Clash;线路;节点;代理;
StartupNotify=false
StartupWMClass=local.ferry.App
EOF
chmod 644 "$stage/usr/share/applications/$app_id.desktop"

installed_kb=$(du -sk "$stage/usr" | awk '{print $1}')

cat > "$stage/DEBIAN/control" <<EOF
Package: ferry
Version: $deb_ver
Section: net
Priority: optional
Architecture: amd64
Installed-Size: $installed_kb
Maintainer: Ferry <https://github.com/Nexus-H313/ai-route>
Homepage: https://github.com/Nexus-H313/ai-route
Depends: python3 (>= 3.10), python3-gi, python3-gi-cairo, python3-yaml, gir1.2-gtk-3.0, curl, iproute2, dbus-user-session | dbus-x11
Recommends: gir1.2-ayatanaappindicator3-0.1 | gir1.2-appindicator3-0.1, librsvg2-common, fonts-wqy-zenhei | fonts-noto-cjk, nftables, libbpf1 | libbpf0
Description: AI route selector and failover proxy for Gemini, Claude and GPT
 Ferry automatically probes AI service routes with dual-endpoint semantic checks,
 eliminates nodes with high TCP retransmissions, and provides automatic Mihomo /
 sing-box dual-core failover for Linux desktops.
EOF

cat > "$stage/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -f -t /usr/share/icons/hicolor || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications || true
fi
# Keep previously enabled root takeover helper in sync on .deb upgrades.
if [ -f /etc/systemd/system/ferry-ai-network@.service ] && [ -d /usr/lib/ferry/network ]; then
    install -d -m755 /usr/local/lib/ferry-network
    install -m644 /usr/lib/ferry/network/handoff.py /usr/lib/ferry/network/mark.bpf.o /usr/local/lib/ferry-network/
    install -m644 /usr/lib/ferry/network/ferry-ai-network@.service /etc/systemd/system/ferry-ai-network@.service
    if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
        systemctl daemon-reload || true
        systemctl try-restart 'ferry-ai-network@*.service' || true
    fi
fi
EOF
chmod 755 "$stage/DEBIAN/postinst"

cat > "$stage/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -f -t /usr/share/icons/hicolor || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database /usr/share/applications || true
fi
case "${1:-}" in
    remove|purge)
        if [ -f /etc/systemd/system/ferry-ai-network@.service ] || [ -d /usr/local/lib/ferry-network ]; then
            if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
                for unit in /etc/systemd/system/multi-user.target.wants/ferry-ai-network@*.service; do
                    [ -L "$unit" ] || continue
                    systemctl disable --now "$(basename "$unit")" || true
                done
                systemctl stop 'ferry-ai-network@*.service' || true
            fi
            rm -f /etc/systemd/system/ferry-ai-network@.service
            rm -rf /usr/local/lib/ferry-network
            if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
                systemctl daemon-reload || true
            fi
        fi
        ;;
esac
EOF
chmod 755 "$stage/DEBIAN/postrm"

compress="${DEB_COMPRESS:--Zgzip}"
dpkg-deb "$compress" --root-owner-group --build "$stage" "$out_deb"
printf 'Built %s (version %s)\n' "$out_deb" "$deb_ver"
