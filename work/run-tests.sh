#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if ! command -v xvfb-run >/dev/null && [ -x work/.test-tools/usr/bin/xvfb-run ]; then
    PATH="$PWD/work/.test-tools/usr/bin:$PATH"
    export PATH
fi
state=$(mktemp -d)
trap 'rm -rf "$state"' EXIT
unset WAYLAND_DISPLAY AT_SPI_BUS_ADDRESS
mkdir -m 700 "$state/runtime"
export XDG_STATE_HOME="$state" XDG_RUNTIME_DIR="$state/runtime" GDK_BACKEND=x11 GSETTINGS_BACKEND=memory NO_AT_BRIDGE=1 FERRY_NO_AUTO_UPDATE=1
if [ "$#" -eq 0 ]; then
    set -- discover -s work -p 'test*.py'
fi
PYTHONPATH="work${PYTHONPATH:+:$PYTHONPATH}" xvfb-run -a dbus-run-session -- /usr/bin/python3 -m unittest "$@"
