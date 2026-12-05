"""Let Antigravity's desktop process and language server share the owned GNOME proxy."""
import os
from pathlib import Path
import stat
import sys
import tempfile


GENERATED = "# Desktop entry managed by ferry for the system Antigravity launcher\n"
LEGACY_GENERATED = "# Desktop entry managed by ai-route for the system Antigravity launcher\n"


def exec_prefix():
    path = str(Path(__file__).resolve())
    # Escape the quoted Exec argument, then the surrounding desktop key-file value.
    arg = "".join("\\" + ch if ch in '"`$\\' else ch for ch in path)
    return '/usr/bin/python3 "' + arg.replace("\\", "\\\\").replace("%", "%%") + '" launch '


def _strip_prefix(command, prefix):
    if command.startswith(prefix):
        return command[len(prefix):]
    # Also strip a legacy wrapper path when upgrading from ~/.local/share/gemini-route.
    marker = '/desktop_client.py" launch '
    if command.startswith('/usr/bin/python3 "') and marker in command:
        _, _, rest = command.partition(marker)
        return rest
    return command


def rewrite(text, active):
    prefix = exec_prefix()
    result = []
    for line in text.splitlines(keepends=True):
        if line.startswith("Exec="):
            command = _strip_prefix(line[len("Exec="):], prefix)
            line = "Exec=" + (prefix if active else "") + command
        result.append(line)
    return "".join(result)


def store_entry(path, text, mode):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.chmod(tmp, mode)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def sync_entries(user_dir, system_dirs, active):
    from gi.repository import GLib
    entries = {}
    for directory in [user_dir, *system_dirs]:
        if directory.is_dir():
            for file in directory.glob("*.desktop"):
                if "antigravity" in file.stem.lower():
                    entries.setdefault(file.name, []).append(file)
    for name, paths in entries.items():
        local = user_dir / name
        if local.is_symlink():
            continue
        try:
            original = local.read_text(encoding="utf-8") if local.is_file() else ""
            overlay = original.startswith((GENERATED, LEGACY_GENERATED))
            source = next((p for p in paths if p != local), None) if overlay or not original else local
            if source is None or (source != local and not active):
                if overlay:
                    local.unlink()
                continue
            raw = source.read_text(encoding="utf-8")
            keys = GLib.KeyFile()
            keys.load_from_data(raw, len(raw.encode()), GLib.KeyFileFlags.NONE)
            if keys.get_string("Desktop Entry", "Name").casefold() not in (
                    "antigravity", "google antigravity", "antigravity app", "google antigravity app"):
                if overlay:
                    local.unlink()
                continue
            content = rewrite(raw, active)
            if source != local:
                content = GENERATED + content
            if content != original:
                user_dir.mkdir(parents=True, exist_ok=True)
                store_entry(local, content, stat.S_IMODE(source.stat().st_mode) & 0o777)
        except (ValueError, OSError, GLib.Error) as err:
            print(f"Antigravity 桌面入口未同步：{name} ({type(err).__name__})", file=sys.stderr)


def sync():
    from gi.repository import GLib
    import subscription
    import system_proxy
    user = Path(GLib.get_user_data_dir()) / "applications"
    dirs = [Path(root) / "applications" for root in GLib.get_system_data_dirs()]
    sync_entries(user, dirs, (subscription.directory() / system_proxy.BACKUP).exists())


def launch(argv):
    from gi.repository import GLib
    import subscription
    import system_proxy
    try:
        if system_proxy.status() == "on":
            address = f"http://127.0.0.1:{subscription.proxy_port()}"
            ignored = system_proxy.Desktop().read(["ignore-hosts"])["ignore-hosts"]
            bypass = ["localhost", "127.0.0.1", "::1", *ignored]
            for key in ("no_proxy", "NO_PROXY"):
                bypass.extend(filter(None, os.environ.get(key, "").split(",")))
            for key in ("http_proxy", "https_proxy", "all_proxy"):
                os.environ[key] = os.environ[key.upper()] = address
            os.environ["no_proxy"] = os.environ["NO_PROXY"] = ",".join(dict.fromkeys(bypass))
    except (ValueError, OSError, RuntimeError, GLib.Error) as err:
        print(f"无法读取系统代理设置 ({type(err).__name__})", file=sys.stderr)
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    if sys.argv[1:] == ["sync"]:
        sync()
    elif sys.argv[1:2] == ["launch"] and len(sys.argv) > 2:
        launch(sys.argv[2:])
    else:
        sys.exit(2)
