"""Exercise real GNOME settings transactions with a private in-memory backend."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from gi.repository import Gio

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"outputs/gemini-route"))
import system_proxy as proxy
import subscription
import route_tool
from control import ControlError


class DesktopProxyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ,XDG_STATE_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        backend = Gio.memory_settings_backend_new()
        desktop = proxy.Desktop
        settings = patch.object(proxy,"Desktop",side_effect=lambda:desktop(backend))
        settings.start()
        self.addCleanup(settings.stop)
        self.desktop = desktop(backend)
        self.desktop.apply({"mode":"auto","autoconfig-url":"https://example.invalid/proxy.pac",
                            "http/host":"old.example","http/port":7080,"http/use-authentication":True})

    def test_first_source_respects_existing_proxy_and_explicit_opt_out(self):
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP="ubuntu:GNOME"), patch.object(subscription, "desktop_ready"):
            self.assertIn("保留", proxy.on_first_source())
            self.assertEqual(self.desktop.read(["mode"]), {"mode":"auto"})
            self.desktop.apply({"mode":"none"})
            self.assertIn("接管", proxy.on_first_source())
            self.assertEqual(proxy.status(), "on")
            proxy.set_enabled(False)
            self.assertEqual(proxy.on_first_source(), "")
            self.assertEqual(self.desktop.read(["mode"]), {"mode":"none"})
            proxy.set_enabled(True)
            proxy.restore()  # Removal of the last source is temporary.
            self.assertIn("接管", proxy.on_first_source())

    def test_first_source_requires_gnome_and_ready_listener(self):
        self.desktop.apply({"mode":"none"})
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP="KDE"):
            self.assertEqual(proxy.on_first_source(), "")
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP="GNOME"), self.assertRaises(ControlError):
            proxy.on_first_source()
        self.assertEqual(self.desktop.read(["mode"]), {"mode":"none"})

    def test_port_must_be_ready_and_ownership_survives_repeated_enable(self):
        original = self.desktop.read(proxy.target(),user=True)
        with self.assertRaises(ControlError):
            proxy.enable()
        self.assertIsNone(proxy.backup())
        with patch.object(subscription,"desktop_ready"):
            proxy.enable()
            proxy.enable()
        self.assertEqual(self.desktop.read(proxy.target()),proxy.target())
        self.assertEqual(proxy.status(),"on")
        self.assertEqual(self.desktop.read(["autoconfig-url"])["autoconfig-url"],"https://example.invalid/proxy.pac")
        proxy.restore()
        self.assertEqual(self.desktop.read(proxy.target(),user=True),original)
        self.assertEqual(proxy.status(),"off")

    def test_stop_guard_waits_for_restart_then_restores_if_offline(self):
        with patch.object(subscription,"desktop_ready"):
            proxy.enable()
        with patch.object(route_tool,"STATE",subscription.directory().parent), patch.object(
                route_tool.time,"sleep"), patch.object(subscription,"desktop_ready"):
            route_tool.desktop_operation("guard")
            self.assertEqual(proxy.status(),"on")
        with patch.object(route_tool,"STATE",subscription.directory().parent), patch.object(
                route_tool.time,"sleep"), patch.object(subscription,"desktop_ready",side_effect=ControlError("offline")):
            route_tool.desktop_operation("guard")
            self.assertEqual(proxy.status(),"off")
        self.assertEqual(self.desktop.read(["mode"])["mode"],"auto")

    def test_external_endpoint_is_preserved_and_others_are_restored(self):
        with patch.object(subscription,"desktop_ready"):
            proxy.enable()
        self.desktop.apply({"socks/host":"other.example","socks/port":1080})
        self.assertEqual(proxy.status(),"external")
        proxy.restore()
        self.assertEqual(self.desktop.read(["mode","socks/host","http/port"]),
                         {"mode":"manual","socks/host":"other.example","http/port":7080})

    def test_changed_port_migrates_owned_endpoints_and_preserves_external_edit(self):
        with patch.object(subscription, "desktop_ready"), patch.object(subscription, "proxy_port", return_value=17893):
            proxy.enable()
        self.desktop.apply({"socks/host":"other.example","socks/port":1080})
        with patch.object(subscription, "proxy_port", return_value=9988):
            proxy.sync_port()
            proxy.sync_port()
            self.assertEqual(self.desktop.read(["http/port","https/port","socks/port"]),
                             {"http/port":9988,"https/port":9988,"socks/port":1080})
            proxy.restore()
        self.assertEqual(self.desktop.read(["http/port","socks/port"]), {"http/port":7080,"socks/port":1080})

    def test_reacquiring_after_external_change_keeps_original_http_backup(self):
        with patch.object(subscription,"desktop_ready"):
            proxy.enable()
            self.desktop.apply({"socks/host":"other.example","socks/port":1080})
            proxy.enable()
        proxy.restore()
        self.assertEqual(self.desktop.read(["http/host","socks/host","socks/port"]),
                         {"http/host":"old.example","socks/host":"other.example","socks/port":1080})
