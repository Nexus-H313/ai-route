"""Test Ferry's power-linked desktop proxy against real, isolated GNOME settings."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gi.repository import Gio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/ferry"))
import route_tool
import subscription
import system_proxy as proxy
from control import ControlError


class DesktopProxyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, XDG_STATE_HOME=temp.name, XDG_DATA_HOME=temp.name,
                   LOCALAPPDATA=temp.name, APPDATA=temp.name, XDG_CURRENT_DESKTOP="GNOME").start()
        patch.object(proxy, "_sync_desktop_launchers").start()
        self.desktop = proxy.Desktop(Gio.memory_settings_backend_new())
        patch.object(proxy, "Desktop", return_value=self.desktop).start()
        patch.object(subscription, "enabled", return_value=True).start()
        self.ready = patch.object(subscription, "wait_ready").start()
        self.publish = proxy.session_environment
        self.env = patch.object(proxy, "session_environment").start()
        self.desktop.apply({"mode":"auto", "autoconfig-url":"https://example.invalid/proxy.pac"})

    def test_start_claims_existing_proxy_and_stop_always_goes_direct(self):
        for mode in ("auto", "manual", "none"):
            with self.subTest(mode=mode):
                self.desktop.apply({"mode":mode, "http/host":"127.0.0.1", "http/port":7890})
                subscription.write_private("desktop-proxy-opt-out.json", True)  # Prior-version preference.
                proxy.claim()
                self.assertEqual(self.desktop.read(proxy.target()), proxy.target())
                self.env.assert_called_with(f"http://127.0.0.1:{subscription.proxy_port()}")
                proxy.direct(force=True)
                self.assertEqual(self.desktop.read(["mode"]), {"mode":"none"})
                self.assertFalse(proxy.backup())
                self.env.assert_called_with("")

    def test_old_backup_and_external_changes_never_restore_another_proxy(self):
        subscription.write_private(proxy.BACKUP, {"applied":proxy.target(), "original":{"mode":"manual"}})
        self.desktop.apply({"mode":"manual", "https/host":"other.example", "https/port":3128})
        proxy.direct()
        self.assertEqual(self.desktop.read(["mode", "autoconfig-url"]),
                         {"mode":"none", "autoconfig-url":"https://example.invalid/proxy.pac"})

    def test_watch_repairs_external_edits_and_new_port_without_repeated_writes(self):
        proxy.claim()
        self.desktop.apply({"mode":"none", "https/host":"other.example"})
        self.assertEqual(proxy.status(), "external")
        proxy.claim(refresh_environment=False)
        self.assertEqual(proxy.status(), "on")
        self.env.reset_mock()
        self.ready.reset_mock()
        proxy.claim(refresh_environment=False)
        self.env.assert_not_called()
        self.ready.assert_not_called()
        with patch.object(subscription, "proxy_port", return_value=9988):
            proxy.claim(refresh_environment=False)
            self.assertEqual(self.desktop.read(proxy.target()), proxy.target())
            self.env.assert_called_once_with("http://127.0.0.1:9988")

    def test_stopped_or_unready_proxy_never_reclaims_direct(self):
        self.ready.side_effect = ControlError("offline")
        with self.assertRaises(ControlError):
            proxy.claim()
        self.assertIsNone(proxy.backup())
        proxy.direct(force=True)
        subscription.write_private("power.json", {"enabled":False})
        self.assertEqual(proxy.claim(), "")
        self.assertEqual(self.desktop.read(["mode"])["mode"], "none")
        self.env.assert_called_once_with("")

    def test_headless_or_non_gnome_fresh_install_leaves_desktop_unmanaged(self):
        with patch.dict(os.environ, XDG_CURRENT_DESKTOP="KDE"):
            self.assertEqual(proxy.claim(), "")
            self.assertEqual(proxy.direct(force=True), "")
        self.assertEqual(self.desktop.read(["mode"])["mode"], "auto")
        self.env.assert_not_called()

    def test_guard_checks_for_recovery_then_goes_direct_on_failure(self):
        proxy.claim()
        with patch.object(route_tool, "STATE", subscription.directory().parent), patch.object(route_tool.time, "sleep"):
            with patch.object(subscription, "desktop_ready"):
                route_tool.desktop_operation("guard")
                self.assertEqual(proxy.status(), "on")
            with patch.object(subscription, "desktop_ready", side_effect=ControlError("offline")):
                route_tool.desktop_operation("guard")
        self.assertEqual(self.desktop.read(["mode"])["mode"], "none")
        self.assertFalse(proxy.backup())

    def test_activation_environment_handles_upper_and_lower_case_and_clears_on_stop(self):
        with patch.object(proxy.subprocess, "run") as run:
            for address in ("http://127.0.0.1:8899", ""):
                self.publish(address)
                args = run.call_args.args[0]
                self.assertEqual(args[:2], ["dbus-update-activation-environment", "--systemd"])
                self.assertEqual(set(args[2:]), {f"{k}={address}" for k in proxy.PROXY_ENV})
