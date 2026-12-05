import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gio, Gtk

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/gemini-route"))
import tray


class TrayWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Gio.Application.get_default()
        if not isinstance(cls.app, Gtk.Application) or not cls.app.get_is_registered():
            cls.app = Gtk.Application(flags=Gio.ApplicationFlags.NON_UNIQUE)
            cls.app.register(None)

    def setUp(self):
        self.window = Gtk.ApplicationWindow(application=self.app, title="Ferry")
        self.window.quit_ferry = Mock(return_value=True)
        self.window.power_button = Gtk.Button(label="停止代理")
        self.addCleanup(self.window.destroy)
        self.window.show()

    def attach(self, connected):
        backend = Mock()
        indicator = backend.Indicator.new.return_value
        indicator.props.connected = connected
        with patch.object(tray, "indicator_backend", return_value=backend):
            tray.attach(self.window)
        return indicator

    def close(self):
        self.window.close()
        while Gtk.events_pending():
            Gtk.main_iteration()

    def test_connected_tray_hides_and_reopens_same_window(self):
        indicator = self.attach(True)
        self.close()
        self.assertFalse(self.window.get_visible())
        self.assertIn(self.window, self.app.get_windows())
        open_item, power_item, quit_item = indicator.set_menu.call_args.args[0].get_children()
        with patch.object(self.window.power_button, "clicked") as toggle:
            self.assertEqual(power_item.get_label(), "停止代理")
            self.window.power_button.set_label("启动代理")
            self.assertEqual(power_item.get_label(), "启动代理")
            power_item.activate()
            toggle.assert_called_once()
        open_item.activate()
        self.assertTrue(self.window.get_visible())
        self.window.quit_ferry.assert_not_called()
        self.assertEqual(quit_item.get_label(), "退出 Ferry")
        quit_item.activate()
        self.window.quit_ferry.assert_called_once()

    def test_disconnected_tray_allows_window_to_close(self):
        self.attach(False)
        self.close()
        self.window.quit_ferry.assert_called_once()

    def test_without_tray_library_window_closes_normally(self):
        with patch.object(tray, "indicator_backend", return_value=None):
            tray.attach(self.window)
        self.close()
        self.window.quit_ferry.assert_called_once()
