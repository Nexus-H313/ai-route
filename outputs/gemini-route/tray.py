"""GNOME AppIndicator for the Ferry desktop window."""
from pathlib import Path

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import GObject, Gtk


def indicator_backend():
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3
        return AyatanaAppIndicator3
    except (ValueError, ImportError):
        try:
            gi.require_version("AppIndicator3", "0.1")
            from gi.repository import AppIndicator3
            return AppIndicator3
        except (ValueError, ImportError):
            return None


def attach(window):
    backend = indicator_backend()
    if backend is None:
        window.connect("delete-event", window.quit_ferry)
        return
    application = window.get_application()
    icon = application.get_application_id()
    if not icon or not Gtk.IconTheme.get_default().has_icon(icon):
        icon = str(Path(__file__).with_name("ai-route.png").resolve())
    indicator = backend.Indicator.new("ferry", icon, backend.IndicatorCategory.APPLICATION_STATUS)
    indicator.set_title(window.get_title())
    menu = Gtk.Menu()
    show = Gtk.MenuItem(label="打开 Ferry")
    show.connect("activate", lambda *_: window.present())
    menu.append(show)
    power_item = Gtk.MenuItem()
    for prop in ("label", "sensitive"):
        window.power_button.bind_property(prop, power_item, prop, GObject.BindingFlags.SYNC_CREATE)
    power_item.connect("activate", lambda *_: window.power_button.clicked())
    menu.append(power_item)
    quit_item = Gtk.MenuItem(label="退出 Ferry")
    quit_item.connect("activate", window.quit_ferry)
    menu.append(quit_item)
    menu.show_all()
    indicator.set_menu(menu)
    indicator.set_secondary_activate_target(show)
    indicator.set_status(backend.IndicatorStatus.ACTIVE)

    def close_to_tray(win, _event):
        # A desktop without a connected tray must still be able to close the app.
        return win.hide_on_delete() if indicator.props.connected else win.quit_ferry()

    window.connect("delete-event", close_to_tray)
    window.connect("destroy", lambda *_: indicator.set_status(backend.IndicatorStatus.PASSIVE))
