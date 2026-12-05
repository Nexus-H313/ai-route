"""Application-local GTK appearance and live system light/dark selection."""
from pathlib import Path

import gi
gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gtk


# Semantic colors are shared by both pages and their popovers.
COLORS = {
    "canvas":     ("#f5f5f7", "#1c1c1e"),
    "toolbar":    ("#f9f9fb", "#262628"),
    "sidebar":    ("#edeef2", "#252528"),
    "surface":    ("#ffffff", "#2c2c2e"),
    "inset":      ("#f1f2f5", "#37373b"),
    "hover":      ("#e5e9ef", "#424247"),
    "segment":    ("#e5e6eb", "#36363a"),
    "segment_on": ("#ffffff", "#55555a"),
    "ink":        ("#1d1d1f", "#f4f4f6"),
    "muted":      ("#555963", "#c4c5ca"),
    "secondary":  ("#606571", "#b0b2ba"),
    "stroke":     ("#d7d9df", "#4b4b51"),
    "line":       ("#e8e9ed", "#404045"),
    "blue":       ("#005bc2", "#82baff"),
    "primary":    ("#0068d6", "#166cce"),
    "pressed":    ("#0054b5", "#125ab2"),
    "selected":   ("#e1edff", "#263d5b"),
    "sel_ink":    ("#073e84", "#d8eaff"),
    "good":       ("#247249", "#80d6a4"),
    "warning":    ("#7e5616", "#f6cb84"),
    "trend_gemini": ("#4269ce", "#92b4ff"),
    "trend_claude": ("#ab563b", "#f2a384"),
    "trend_openai": ("#227864", "#75cdb4"),
    "warn_bg":    ("#fff4df", "#423623"),
}

_provider = None
_refresh = None
_mode = "system"


def set_mode(mode):
    global _mode
    if mode == _mode:
        return
    _mode = mode
    if _refresh:
        _refresh()



def load_style():
    global _provider, _refresh
    screen = Gdk.Screen.get_default()
    if screen is None or _provider is not None:
        return
    settings = Gtk.Settings.get_for_screen(screen)
    applying = False
    css = Path(__file__).with_name("theme.css").read_text()
    provider = Gtk.CssProvider()

    def update(*_):
        nonlocal applying
        if applying:
            return
        applying = True
        try:
            if _mode == "system":
                # Undo our local GTK override only when leaving an explicit theme.
                if getattr(update, "forced", False):
                    settings.reset_property("gtk-application-prefer-dark-theme")
                    update.forced = False
            else:
                settings.set_property("gtk-application-prefer-dark-theme", _mode == "dark")
                update.forced = True
            name = (settings.get_property("gtk-theme-name") or "").lower()
            dark = (_mode == "dark" or (_mode == "system" and (
                settings.get_property("gtk-application-prefer-dark-theme") or "dark" in name or "inverse" in name)))
        finally:
            applying = False
        colors = "\n".join(f"@define-color route_{key} {pair[int(dark)]};" for key,pair in COLORS.items())
        provider.load_from_data((colors + "\n" + css).encode())

    _refresh = update
    update()
    Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    settings.connect("notify::gtk-theme-name", update)
    settings.connect("notify::gtk-application-prefer-dark-theme", update)
    _provider = provider
