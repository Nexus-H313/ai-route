"""Regression tests for Linux auto-updater, KDE proxy, uninstall.sh, and .deb builder."""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "outputs/ferry"
sys.path.insert(0, str(SRC))

import linux_updater
import platform_ops
import storage
import subscription
import win_updater


@unittest.skipIf(platform_ops.IS_WINDOWS, "Linux-only enhancements test suite")
class LinuxUpdaterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(patch.stopall)
        root = Path(self.temp.name)
        patch.dict(os.environ, XDG_STATE_HOME=str(root), LOCALAPPDATA=str(root), APPDATA=str(root)).start()
        patch.object(storage, "STATE", root / "ferry").start()
        patch.object(storage, "state_dir", return_value=root / "ferry").start()
        patch.object(subscription, "enabled", return_value=False).start()

    def _make_tarball(self, path, files, symlinks=()):
        with tarfile.open(path, "w:gz") as tf:
            for name, content in files.items():
                data = content.encode("utf-8") if isinstance(content, str) else content
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755 if name.endswith(".sh") else 0o644
                tf.addfile(info, io.BytesIO(data))
            for name, target in symlinks:
                info = tarfile.TarInfo(name)
                info.type = tarfile.SYMTYPE
                info.linkname = target
                tf.addfile(info)

    def test_check_download_verify_and_apply_tarball_update(self):
        marker = Path(self.temp.name) / "installed.txt"
        archive_src = Path(self.temp.name) / "src.tar.gz"
        self._make_tarball(archive_src, {
            "ferry/install.sh": f"#!/bin/sh\necho ok > '{marker}'\n",
            "ferry/version.txt": "9.9.9\n",
        })
        payload = archive_src.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/latest":
                    base = f"http://127.0.0.1:{self.server.server_port}"
                    body = json.dumps({
                        "tag_name": "v9.9.9",
                        "html_url": "https://example.test/releases/v9.9.9",
                        "body": "Linux release notes",
                        "assets": [
                            {"name": linux_updater.TARBALL_ASSET, "size": len(payload),
                             "browser_download_url": base + "/tarball"},
                            {"name": linux_updater.CHECKSUM_ASSET,
                             "browser_download_url": base + "/sums"},
                        ],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/sums":
                    body = f"{digest}  {linux_updater.TARBALL_ASSET}\n".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/tarball":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        with patch.object(linux_updater, "LATEST_API", f"http://127.0.0.1:{srv.server_port}/latest"):
            info = linux_updater.check_for_update(current="0.4.4", record=True)
        self.assertTrue(info["has_update"])
        self.assertTrue(info["can_self_update"])
        self.assertEqual(info["latest"], "9.9.9")

        downloaded = linux_updater.download_and_verify(info, dest_dir=Path(self.temp.name) / "dl")
        self.assertTrue(downloaded.is_file())
        self.assertTrue(linux_updater.apply_tarball_update(downloaded))
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "ok")

    def test_download_rejects_bad_sha256(self):
        payload = b"corrupted-tarball"
        bad_digest = "0" * 64

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = f"{bad_digest}  {linux_updater.TARBALL_ASSET}\n".encode() if self.path == "/sums" else payload
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        dl_dir = Path(self.temp.name) / "bad-dl"
        with self.assertRaises(linux_updater.UpdateError):
            linux_updater.download_and_verify(
                {"tag": "v9.9.9", "tarball_url": base + "/tar", "checksum_url": base + "/sums"},
                dest_dir=dl_dir,
            )
        self.assertFalse((dl_dir / f"{linux_updater.TARBALL_ASSET}.part").exists())

    def test_safe_extract_rejects_path_traversal_and_escaping_symlink(self):
        bad_trav = Path(self.temp.name) / "trav.tar.gz"
        self._make_tarball(bad_trav, {"../escape.sh": "bad"})
        with self.assertRaises(linux_updater.UpdateError):
            linux_updater.safe_extract_tarball(bad_trav, Path(self.temp.name) / "out1")

        bad_sym = Path(self.temp.name) / "sym.tar.gz"
        self._make_tarball(bad_sym, {"ferry/install.sh": "#!/bin/sh\n"}, symlinks=[("ferry/link", "/etc/passwd")])
        with self.assertRaises(linux_updater.UpdateError):
            linux_updater.safe_extract_tarball(bad_sym, Path(self.temp.name) / "out2")

    def test_should_auto_check_respects_env_flag_and_interval(self):
        self.assertEqual(linux_updater.AUTO_INTERVAL_SECONDS, 6 * 3600)
        with patch.dict(os.environ, {"FERRY_NO_AUTO_UPDATE": "1"}):
            self.assertFalse(linux_updater.should_auto_check(now=100000))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FERRY_NO_AUTO_UPDATE", None)
            win_updater.set_auto_check_enabled(True)
            self.assertTrue(linux_updater.should_auto_check(now=100000))
            win_updater._record_check(now=100000)
            self.assertFalse(linux_updater.should_auto_check(now=100000 + 3600))
            self.assertTrue(linux_updater.should_auto_check(now=100000 + win_updater.AUTO_INTERVAL_SECONDS))

    def test_auto_prompt_once_per_version_and_stale_refresh_on_open(self):
        import time
        from types import SimpleNamespace
        import window

        visible = [True]
        opened = []
        refreshed = []
        fake = SimpleNamespace(
            available_update=None,
            pending_update_prompt=None,
            update_checking=False,
            _update_dialog_open=False,
            get_visible=lambda: visible[0],
            open_update_dialog=lambda info, allow_skip=True: opened.append((info["latest"], allow_skip)),
            check_updates=lambda **kw: refreshed.append(kw),
        )

        info_15 = {"current": "0.4.14", "latest": "0.4.15", "has_update": True, "checked_at": time.time()}
        window.RouteWindow._maybe_prompt_update(fake, info_15)
        self.assertEqual(opened, [("0.4.15", True)])
        # Same version must not pop up a second time.
        window.RouteWindow._maybe_prompt_update(fake, info_15)
        self.assertEqual(opened, [("0.4.15", True)])

        # Newer version while window is hidden defers until window becomes visible.
        visible[0] = False
        info_16 = {"current": "0.4.14", "latest": "0.4.16", "has_update": True, "checked_at": time.time()}
        window.RouteWindow._maybe_prompt_update(fake, info_16)
        self.assertEqual(opened, [("0.4.15", True)])
        self.assertEqual(fake.pending_update_prompt, info_16)
        visible[0] = True
        window.RouteWindow._maybe_prompt_pending_update(fake)
        self.assertEqual(opened, [("0.4.15", True), ("0.4.16", True)])
        self.assertIsNone(fake.pending_update_prompt)

        # Clicking open_available_update on a stale cached badge triggers a live refresh first.
        stale_info = dict(info_15, checked_at=time.time() - linux_updater.CACHE_FRESH_SECONDS - 10)
        fake.available_update = stale_info
        window.RouteWindow.open_available_update(fake)
        self.assertEqual(len(refreshed), 1)
        self.assertTrue(refreshed[0]["manual"])
        self.assertEqual(refreshed[0]["fallback_info"], stale_info)
        self.assertTrue(refreshed[0]["allow_skip_on_manual"])

    def test_quota_summary_displays_monthly_reset_day_for_jms(self):
        import management_view
        usage = {"total": 1000000000000, "upload": 0, "download": 104857600, "reset_day": 10}
        summary, expiry, frac = management_view.quota_summary(usage)
        self.assertIn("已用 100 MiB", summary)
        self.assertIn("总额 931.3 GiB", summary)
        self.assertEqual(expiry, "每月 10 日重置流量")
        self.assertIsNotNone(frac)
        self.assertGreater(frac, 0.0)

    def test_deb_mode_check_download_and_pkexec_apply_and_cancel(self):
        deb_bytes = b"!<arch>\nfake-deb-payload"
        digest = hashlib.sha256(deb_bytes).hexdigest()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                base = f"http://127.0.0.1:{self.server.server_port}"
                if self.path == "/latest":
                    body = json.dumps({
                        "tag_name": "v9.9.9",
                        "html_url": "https://example.test/releases/v9.9.9",
                        "body": "deb update notes",
                        "assets": [
                            {"name": linux_updater.DEB_ASSET, "size": len(deb_bytes),
                             "browser_download_url": base + "/deb"},
                            {"name": linux_updater.CHECKSUM_ASSET,
                             "browser_download_url": base + "/sums"},
                        ],
                    }).encode("utf-8")
                elif self.path == "/sums":
                    body = f"{digest}  {linux_updater.DEB_ASSET}\n".encode("utf-8")
                elif self.path == "/deb":
                    body = deb_bytes
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        with patch.object(linux_updater, "is_deb_managed", return_value=True), \
                patch.object(linux_updater, "LATEST_API", f"http://127.0.0.1:{srv.server_port}/latest"):
            info = linux_updater.check_for_update(current="0.4.5", record=False)
        self.assertTrue(info["deb_managed"])
        self.assertTrue(info["can_self_update"])
        deb_path = linux_updater.download_and_verify(info, dest_dir=Path(self.temp.name) / "deb-dl")
        self.assertEqual(deb_path.name, linux_updater.DEB_ASSET)
        self.assertEqual(deb_path.stat().st_mode & 0o777, 0o644)

        calls = []
        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(linux_updater.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"), \
                patch.object(linux_updater.os, "geteuid", return_value=1000), \
                patch.object(linux_updater.subprocess, "run", side_effect=fake_run):
            self.assertTrue(linux_updater.apply_update(info, deb_path))
        self.assertEqual(calls[0], ["/usr/bin/pkexec", "/usr/bin/apt-get", "install", "-y", str(deb_path.resolve())])
        self.assertIn(["systemctl", "--user", "daemon-reload"], calls)
        self.assertIn(["systemctl", "--user", "enable", "--now", "ferry-launcher-sync.path"], calls)

        cancel_res = subprocess.CompletedProcess([], 126, "", "dismissed")
        with patch.object(linux_updater.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"), \
                patch.object(linux_updater.os, "geteuid", return_value=1000), \
                patch.object(linux_updater.subprocess, "run", return_value=cancel_res):
            with self.assertRaises(linux_updater.UpdateCancelled):
                linux_updater.apply_deb_update(deb_path)


@unittest.skipIf(platform_ops.IS_WINDOWS, "Linux-only KDE proxy tests")
class KdeProxyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, XDG_STATE_HOME=self.temp.name, XDG_DATA_HOME=self.temp.name,
                   LOCALAPPDATA=self.temp.name, APPDATA=self.temp.name, XDG_CURRENT_DESKTOP="KDE").start()
        patch.object(subscription, "enabled", return_value=True).start()
        patch.object(subscription, "wait_ready").start()

    def test_kde_claim_status_external_and_direct(self):
        import system_proxy as proxy

        class FakeKde:
            def __init__(self):
                self.store = {"ProxyType": "0"}

            def read(self, names, *, user=False):
                return {k: self.store.get(k, "") for k in names}

            def apply(self, values):
                for k, v in values.items():
                    if v is None:
                        self.store.pop(k, None)
                    else:
                        self.store[k] = str(v)

        fake = FakeKde()
        with patch.object(proxy, "kde_tools", return_value=("/usr/bin/kreadconfig6", "/usr/bin/kwriteconfig6")), \
                patch.object(proxy, "KdeDesktop", return_value=fake), \
                patch.object(proxy, "session_environment") as env, \
                patch.object(proxy, "_sync_desktop_launchers") as sync_launchers:
            self.assertEqual(proxy.claim(), "系统代理已由 Ferry 接管。")
            self.assertEqual(proxy.status(), "on")
            self.assertEqual(fake.store["ProxyType"], "1")
            env.assert_called_with(f"http://127.0.0.1:{subscription.proxy_port()}")
            self.assertEqual(sync_launchers.call_count, 1)

            fake.store["httpProxy"] = "http://127.0.0.1:7890"
            self.assertEqual(proxy.status(), "external")

            self.assertEqual(proxy.direct(), "系统代理已关闭，使用原始网络。")
            self.assertEqual(fake.store["ProxyType"], "0")
            self.assertEqual(proxy.status(), "off")
            env.assert_called_with("")
            self.assertEqual(sync_launchers.call_count, 2)


@unittest.skipIf(platform_ops.IS_WINDOWS, "Linux-only uninstall and .deb packaging tests")
class LinuxPackagingAndUninstallTests(unittest.TestCase):
    def test_uninstall_script_preserves_state_by_default_and_purges_with_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            app = home / ".local/share/ferry"
            bin_dir = home / ".local/bin"
            units = home / ".config/systemd/user"
            apps = home / ".local/share/applications"
            icons = home / ".local/share/icons/hicolor/512x512/apps"
            state = home / ".local/state/ferry"
            for d in (app, bin_dir, units, apps, icons, state / "subscription"):
                d.mkdir(parents=True, exist_ok=True)
            (app / "route_tool.py").write_text("#!/usr/bin/python3\n", encoding="utf-8")
            (bin_dir / "ferry").symlink_to(app / "route_tool.py")
            (bin_dir / "ai-route").symlink_to(app / "route_tool.py")
            (units / "ferry.service").write_text("[Unit]\n", encoding="utf-8")
            (apps / "local.ferry.App.desktop").write_text("[Desktop Entry]\n", encoding="utf-8")
            (icons / "local.ferry.App.png").write_bytes(b"PNG")
            (state / "subscription/source.json").write_text("{}", encoding="utf-8")

            env = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / ".local/share"),
                       XDG_STATE_HOME=str(home / ".local/state"))
            res = subprocess.run(["/bin/sh", str(SRC / "uninstall.sh")], env=env, capture_output=True, text=True, check=True)
            self.assertIn("已卸载", res.stdout)
            self.assertFalse(app.exists())
            self.assertFalse((bin_dir / "ferry").exists())
            self.assertFalse((units / "ferry.service").exists())
            self.assertFalse((apps / "local.ferry.App.desktop").exists())
            self.assertTrue((state / "subscription/source.json").is_file())

            res2 = subprocess.run(["/bin/sh", str(SRC / "uninstall.sh"), "--purge"], env=env, capture_output=True, text=True, check=True)
            self.assertIn("清空状态目录", res2.stdout)
            self.assertFalse(state.exists())

    @unittest.skipUnless(shutil.which("dpkg-deb") and (SRC / "runtime/mihomo").is_file(),
                         "dpkg-deb or bundled Linux cores unavailable")
    def test_build_deb_produces_valid_package_with_rewritten_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            deb = Path(tmp) / "ferry-test.deb"
            env = dict(os.environ, DEB_COMPRESS="-Znone")
            subprocess.run(["/bin/sh", str(REPO / "work/build-deb.sh"), "0.4.5", str(deb)],
                           env=env, check=True, capture_output=True, text=True)
            self.assertTrue(deb.is_file())
            pkg = subprocess.check_output(["dpkg-deb", "-f", str(deb), "Package"], text=True).strip()
            ver = subprocess.check_output(["dpkg-deb", "-f", str(deb), "Version"], text=True).strip()
            self.assertEqual((pkg, ver), ("ferry", "0.4.5"))
            contents = subprocess.check_output(["dpkg-deb", "-c", str(deb)], text=True)
            for needle in ("./usr/lib/ferry/route_tool.py", "./usr/lib/ferry/version.txt",
                           "./usr/bin/ferry", "./usr/lib/systemd/user/ferry-proxy.service",
                           "./usr/lib/systemd/user/default.target.wants/ferry-launcher-sync.path",
                           "./usr/share/applications/local.ferry.App.desktop"):
                self.assertIn(needle, contents)
            extracted = Path(tmp) / "ext"
            subprocess.run(["dpkg-deb", "-x", str(deb), str(extracted)], check=True)
            unit_text = (extracted / "usr/lib/systemd/user/ferry-proxy.service").read_text(encoding="utf-8")
            self.assertIn("/usr/lib/ferry/subscription.py", unit_text)
            self.assertNotIn("%h/.local/share/ferry/", unit_text)


@unittest.skipIf(platform_ops.IS_WINDOWS, "Linux GTK3 update badge UI test")
class LinuxUpdateBadgeUiTests(unittest.TestCase):
    def test_tray_update_item_added_and_removed_dynamically(self):
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gio, Gtk
        import tray

        app = Gio.Application.get_default()
        if not isinstance(app, Gtk.Application) or not app.get_is_registered():
            app = Gtk.Application(flags=Gio.ApplicationFlags.NON_UNIQUE)
            app.register(None)
        win = Gtk.ApplicationWindow(application=app, title="Ferry")
        win.quit_ferry = Mock(return_value=True)
        win.power_button = Gtk.Button(label="启动代理")
        win.open_update_dialog = Mock()
        self.addCleanup(win.destroy)

        backend = Mock()
        indicator = backend.Indicator.new.return_value
        indicator.props.connected = True
        with patch.object(tray, "indicator_backend", return_value=backend):
            tray.attach(win)
        passed_icon = backend.Indicator.new.call_args.args[1]
        self.assertTrue(passed_icon.endswith("ferry.png"))
        menu = indicator.set_menu.call_args.args[0]
        self.assertEqual(len(menu.get_children()), 3)

        info = {"latest": "9.9.9", "current": "0.4.5"}
        win.tray_set_update(info)
        self.assertEqual(len(menu.get_children()), 4)
        self.assertIn("9.9.9", menu.get_children()[2].get_label())
        menu.get_children()[2].activate()
        win.open_update_dialog.assert_called_once_with(info, allow_skip=True)

        win.tray_set_update(None)
        self.assertEqual(len(menu.get_children()), 3)

    def test_settings_view_per_service_check_toggles_and_follow_hint(self):
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gio, Gtk
        import settings_view
        import storage

        app = Gio.Application.get_default()
        if not isinstance(app, Gtk.Application) or not app.get_is_registered():
            app = Gtk.Application(flags=Gio.ApplicationFlags.NON_UNIQUE)
            app.register(None)
        owner = Gtk.ApplicationWindow(application=app, title="Ferry")
        owner.apply_setting = Mock()
        owner.open_guide = Mock()
        owner.open_available_update = Mock()
        owner.check_updates = Mock()
        self.addCleanup(owner.destroy)

        view = settings_view.SettingsView(owner)
        for key in ("check_gemini", "check_claude", "check_openai"):
            self.assertIn(key, view.controls)

        prefs = storage.preferences()
        with patch.object(subscription, "enabled", return_value=True), \
                patch.object(subscription, "general_follow", return_value="gemini"):
            view.sync(prefs, True, True, "独立订阅", "gemini", "")
            self.assertFalse(view.follow_hint.get_visible())
            prefs_off = dict(prefs, check_gemini=False)
            view.sync(prefs_off, True, True, "独立订阅", "gemini", "")
            self.assertTrue(view.follow_hint.get_visible())
            self.assertIn("Gemini", view.follow_hint.get_text())


if __name__ == "__main__":
    unittest.main()
