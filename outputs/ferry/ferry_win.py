"""Windows desktop entrypoint for Ferry (PySide6 + bundled supervisor)."""
import os
import sys


def _smoke_test(report_path=None):
    """Verify bundled resources and PySide6 UI inside the frozen Windows executable."""
    import traceback
    from pathlib import Path

    def _emit(text):
        if report_path:
            Path(report_path).write_text(text + "\n", encoding="utf-8")
        try:
            print(text)
        except OSError:
            pass

    try:
        import core_runtime
        import platform_ops
        import qr_import
        import qt_app
        import subprocess
        from PySide6.QtWidgets import QApplication

        res = platform_ops.resource_dir()
        required = (
            "runtime/mihomo.exe",
            "runtime/sing-box.exe",
            "runtime/qr-decode.exe",
            "rules/cn-domain.mrs",
            "rules/cn-ip.srs",
            "ferry.png",
            "ferry.ico",
        )
        missing = [rel for rel in required if not (res / rel).is_file()]
        if missing:
            raise RuntimeError(f"Missing bundled files in {res}: {missing}")

        # Verify frozen runtime executables actually run from the PyInstaller bundle.
        subprocess.run([core_runtime.binary("mihomo"), "-v"], check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **platform_ops.popen_kwargs())
        subprocess.run([core_runtime.binary("sing-box"), "version"], check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **platform_ops.popen_kwargs())
        if qr_import.decode_pixels(32, 32, 4, 32 * 4, b"\xff" * (32 * 32 * 4)) is not None:
            raise RuntimeError("qr-decode.exe returned unexpected payload for blank buffer")

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        win = qt_app.FerryMainWindow()
        try:
            for page in ("home", "service:gemini", "service:claude", "service:openai",
                         "sources", "proxy", "connections", "stats", "settings"):
                win.navigate(page)
            app.processEvents()
        finally:
            win.timer.stop()
            if win.tray is not None:
                win.tray.hide()
            win.close()
        _emit(f"OK: Ferry Windows smoke test passed (frozen={getattr(sys, 'frozen', False)}, resources={res})")
        return 0
    except BaseException:
        _emit(traceback.format_exc())
        return 1


def _release_proxy():
    """Release Ferry-owned Windows system proxy & env vars without removing autostart."""
    import win_proxy

    try:
        win_proxy.direct()
    except Exception:
        pass
    return 0


def _uninstall_cleanup():
    """Release Ferry-owned Windows proxy settings and autostart entry before uninstall."""
    import platform_ops
    import win_proxy

    try:
        win_proxy.direct()
    except Exception:
        pass
    try:
        platform_ops.set_autostart(False)
    except Exception:
        pass
    return 0


def main():
    args = sys.argv[1:]
    if args:
        if args[0] == "--smoke-test":
            return _smoke_test(args[1] if len(args) > 1 else None)
        if args[0] == "--release-proxy":
            return _release_proxy()
        if args[0] == "--uninstall-cleanup":
            return _uninstall_cleanup()
        if args == ["--minimized"]:
            import platform_ops
            import qt_app
            platform_ops.enable_win_kill_on_close()
            return qt_app.show(start_minimized=True)
        import route_tool
        return route_tool.main()
    import platform_ops
    import qt_app
    platform_ops.enable_win_kill_on_close()
    return qt_app.show()


if __name__ == "__main__":
    sys.exit(main())
