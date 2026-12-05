"""Windows desktop entrypoint for Ferry (PySide6 + bundled supervisor)."""
import sys


def main():
    if len(sys.argv) > 1:
        import route_tool
        return route_tool.main()
    import qt_app
    return qt_app.show()


if __name__ == "__main__":
    sys.exit(main())
