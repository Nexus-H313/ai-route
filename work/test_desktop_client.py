import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/gemini-route"))
import desktop_client as client
import subscription
import system_proxy


class LauncherTests(unittest.TestCase):
    entry = '[Desktop Entry]\nType=Application\nName=Antigravity\nExec="/opt/With Spaces/antigravity" %U\n'

    def test_installs_after_subscription_and_vendor_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            user, vendor = Path(tmp) / "user", Path(tmp) / "vendor"
            vendor.mkdir()
            local, source = (p / "antigravity.desktop" for p in (user, vendor))
            client.sync_entries(user, [vendor], True)
            source.write_text(self.entry)
            client.sync_entries(user, [vendor], True)
            self.assertIn(client.exec_prefix() + '"/opt/With Spaces/antigravity" %U', local.read_text())
            source.write_text(self.entry.replace("%U", "--new %F"))
            client.sync_entries(user, [vendor], True)
            self.assertIn("--new %F", local.read_text())
            client.sync_entries(user, [vendor], False)
            self.assertFalse(local.exists())
            self.assertIn("--new %F", source.read_text())

    def test_local_launcher_preserves_actions_and_user_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            user = Path(tmp)
            file = user / "antigravity.desktop"
            original = self.entry + "\n[Desktop Action New]\nName=New\nExec=antigravity --new %f\n"
            file.write_text(original)
            for _ in range(2):
                client.sync_entries(user, [], True)
            self.assertEqual(file.read_text().count(client.exec_prefix()), 2)
            file.write_text(file.read_text().replace("--new", "--user-edit"))
            client.sync_entries(user, [], False)
            self.assertEqual(file.read_text(), original.replace("--new", "--user-edit"))

    def test_child_uses_current_port_and_preserves_arguments_and_loopback(self):
        with patch.dict(os.environ, {"NO_PROXY":"example.test"}, clear=True), patch.object(
                system_proxy, "status", return_value="on"), patch.object(subscription, "proxy_port", return_value=9988), patch.object(
                system_proxy, "Desktop") as desktop, patch.object(os, "execvp") as run:
            desktop.return_value.read.return_value = {"ignore-hosts":[".lan"]}
            args = ["/opt/With Spaces/antigravity", "https://example.test/a?x=%20"]
            client.launch(args)
            run.assert_called_once_with(args[0], args)
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:9988")
            self.assertEqual(os.environ["http_proxy"], os.environ["HTTPS_PROXY"])
            self.assertEqual(set(os.environ["NO_PROXY"].split(",")), {"localhost","127.0.0.1","::1",".lan","example.test"})
        with patch.dict(os.environ, {}, clear=True), patch.object(system_proxy, "status", return_value="external"), patch.object(os, "execvp"):
            client.launch(["antigravity"])
            self.assertNotIn("HTTP_PROXY", os.environ)
