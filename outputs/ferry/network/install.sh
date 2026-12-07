#!/bin/sh
# One-time system integration for Ferry's Debian installation.
set -eu
uid=${1:?Expected desktop user UID}
case "$uid" in ''|*[!0-9]*) exit 2;; esac
[ "$uid" -ge 1000 ] && [ "$uid" -ne 65534 ] && id "$uid" >/dev/null
[ "$(id -u)" -eq 0 ] || { echo 'Run with pkexec or sudo.' >&2; exit 1; }
[ -x /usr/lib/ferry/runtime/mihomo ] && [ -x /usr/sbin/nft ] && [ "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs ]
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
dest=/usr/local/lib/ferry-network
install -d -m755 "$dest"
install -m644 "$src/handoff.py" "$src/mark.bpf.o" "$dest/"
install -m644 "$src/ferry-ai-network@.service" /etc/systemd/system/ferry-ai-network@.service
systemctl daemon-reload
systemctl enable "ferry-ai-network@$uid.service"
systemctl restart "ferry-ai-network@$uid.service"
