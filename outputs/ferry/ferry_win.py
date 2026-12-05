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
        import platform_ops
        import qt_app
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


def main():
    if len(sys.argv) > 1:
        if sys.argv[1] == "--smoke-test":
            return _smoke_test(sys.argv[2] if len(sys.argv) > 2 else None)
        import route_tool
        return route_tool.main()
    import qt_app
    return qt_app.show()


if __name__ == "__main__":
    sys.exit(main())
