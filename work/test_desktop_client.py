import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/ferry"))
import desktop_client as client
import subscription
import system_proxy


class LauncherTests(unittest.TestCase):
    entry = '[Desktop Entry]\nType=Application\nName=Antigravity\nExec="/opt/With Spaces/antigravity" %U\n'

    def test_takeover_uses_heartbeat_without_restarting_clients_or_reinstalling(self):
        with patch.object(subscription, "require_running"), patch.object(subscription, "wait_ready"), \
                patch.object(subscription, "proxy_port", return_value=8899), \
                patch.object(client, "network_takeover", return_value={"processes":{"101":7897}}), \
                patch.object(client.subprocess, "run") as spawn:
            self.assertIn("8899", client.ensure_network_takeover())
            spawn.assert_not_called()

    def test_takeover_reports_canceled_authorization(self):
        from types import SimpleNamespace
        with patch.object(subscription, "require_running"), patch.object(subscription, "wait_ready"), \
                patch.object(subscription, "proxy_port", return_value=8899), \
                patch.object(client, "network_takeover", return_value={}), \
                patch.object(Path, "is_file", return_value=True), \
                patch.object(client.subprocess, "run", side_effect=[SimpleNamespace(returncode=3),
                                                                    SimpleNamespace(returncode=126)]) as run:
            with self.assertRaisesRegex(RuntimeError,"授权未完成"):
                client.ensure_network_takeover()
            self.assertEqual(run.call_args.args[0][0], "/usr/bin/pkexec")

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

    def test_manages_codex_claude_vscode_and_cursor_without_touching_unrelated(self):
        with tempfile.TemporaryDirectory() as tmp:
            user, vendor = Path(tmp) / "user", Path(tmp) / "vendor"
            vendor.mkdir()
            (vendor / "chatgpt.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=ChatGPT\nExec=chatgpt %U\n"
            )
            (vendor / "com.anthropic.Claude.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Claude\nExec=claude-desktop %U\n"
            )
            (vendor / "com.microsoft.VSCode.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Visual Studio Code\nExec=/usr/share/code/code %F\n"
            )
            (vendor / "cursor.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Cursor\nExec=/usr/share/cursor/cursor %F\n"
            )
            (vendor / "barcode.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Barcode Scanner\nExec=barcode %F\n"
            )
            (vendor / "claude-code-url-handler.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Claude Code URL Handler\nExec=claude --handle-uri %u\n"
            )

            managed = client.sync_entries(user, [vendor], True)
            self.assertEqual(set(managed), {"codex", "claude", "vscode", "cursor"})
            for fname in ("chatgpt.desktop", "com.anthropic.Claude.desktop",
                          "com.microsoft.VSCode.desktop", "cursor.desktop"):
                self.assertIn(client.exec_prefix(), (user / fname).read_text())
            self.assertFalse((user / "barcode.desktop").exists())
            self.assertFalse((user / "claude-code-url-handler.desktop").exists())

            client.sync_entries(user, [vendor], False)
            for fname in ("chatgpt.desktop", "com.anthropic.Claude.desktop",
                          "com.microsoft.VSCode.desktop", "cursor.desktop"):
                self.assertFalse((user / fname).exists())

    def test_kde_launch_injects_proxy_even_when_gnome_schema_missing(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
                system_proxy, "status", return_value="on"), patch.object(
                system_proxy, "backup", return_value={"backend": "kde", "applied": {}}), patch.object(
                system_proxy, "KdeDesktop") as kde, patch.object(
                system_proxy, "Desktop", side_effect=RuntimeError("no gnome")), patch.object(
                subscription, "proxy_port", return_value=8899), patch.object(os, "execvp") as run:
            kde.return_value.read.return_value = {"NoProxyFor": "localhost,127.0.0.1,.corp"}
            client.launch(["chatgpt"])
            run.assert_called_once_with("chatgpt", ["chatgpt"])
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:8899")
            self.assertIn(".corp", os.environ["NO_PROXY"].split(","))

    def test_audit_running_clients_detects_missing_and_mismatched_and_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            user = Path(tmp) / "user"
            user.mkdir()
            wrapper = Path(tmp) / "code-proxy"
            wrapper.write_text("#!/bin/sh\nexport HTTP_PROXY=http://127.0.0.1:7897\nexec /usr/share/code/code \"$@\"\n")
            (user / "com.microsoft.VSCode.desktop").write_text(
                f"[Desktop Entry]\nType=Application\nName=Visual Studio Code\nExec={wrapper} %F\n"
            )

            def add_proc(pid, cmdline, env_map):
                p = proc / str(pid)
                p.mkdir(parents=True)
                (p / "cmdline").write_bytes(b"\0".join(s.encode() for s in cmdline) + b"\0")
                (p / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env_map.items()) + b"\0")

            # Codex Desktop missing proxy
            add_proc(101, ["/usr/lib/chatgpt/ChatGPT"], {"DISPLAY": ":0"})
            add_proc(102, ["/usr/lib/chatgpt/resources/codex", "app-server"],
                     {"CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "Codex Desktop"})
            # Chromium helper should be ignored
            add_proc(103, ["/usr/lib/chatgpt/ChatGPT", "--type=renderer"], {})
            # VSCode Codex pointing to old port 7897
            add_proc(201, ["/home/u/.vscode/extensions/openai.chatgpt/bin/codex", "app-server"],
                     {"CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "codex_vscode",
                      "HTTPS_PROXY": "http://127.0.0.1:7897"})
            # Antigravity healthy on 8899
            add_proc(301, ["/opt/antigravity/antigravity"], {"HTTPS_PROXY": "http://127.0.0.1:8899"})

            issues = client.audit_running_clients(
                expected_port=8899, proc_root=proc, user_dir=user, system_dirs=[]
            )
            by_id = {item["app_id"]: item for item in issues}
            self.assertEqual(set(by_id), {"codex", "vscode"})
            self.assertEqual(by_id["codex"]["reason"], "missing")
            self.assertEqual(by_id["codex"]["main_pids"], [101])
            self.assertEqual(by_id["codex"]["backend_pids"], [102])
            self.assertEqual(by_id["vscode"]["reason"], "mismatch")
            self.assertEqual(by_id["vscode"]["current_proxy"], "http://127.0.0.1:7897")
            self.assertIn("7897", by_id["vscode"]["wrapper_warning"])

    def test_restart_client_terminates_and_relaunches_with_ferry_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            user = Path(tmp) / "user"
            user.mkdir()
            (user / "chatgpt.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=ChatGPT\nExec=chatgpt %U\n"
            )
            p_main = proc / "401"
            p_main.mkdir(parents=True)
            (p_main / "cmdline").write_bytes(b"/usr/lib/chatgpt/ChatGPT\0")
            (p_main / "environ").write_bytes(b"DISPLAY=:0\0")

            killed = []

            def fake_kill(pid, sig):
                killed.append((pid, sig))
                target = proc / str(pid)
                if target.exists():
                    for child in target.iterdir():
                        child.unlink()
                    target.rmdir()

            with patch.object(os, "kill", side_effect=fake_kill), patch.object(
                    client.subprocess, "Popen") as popen, patch.object(
                    system_proxy, "Desktop") as desktop:
                desktop.return_value.read.return_value = {"ignore-hosts": [".local"]}
                msg = client.restart_client(
                    "codex", expected_port=8899, proc_root=proc, wait_seconds=1.0,
                    user_dir=user, system_dirs=[],
                )
                self.assertIn("127.0.0.1:8899", msg)
                self.assertEqual(killed, [(401, client.signal.SIGTERM)])
                popen.assert_called_once()
                args, kwargs = popen.call_args
                self.assertEqual(args[0], ["chatgpt"])
                self.assertEqual(kwargs["env"]["HTTPS_PROXY"], "http://127.0.0.1:8899")
                self.assertEqual(kwargs["env"]["HTTP_PROXY"], "http://127.0.0.1:8899")
                self.assertTrue(kwargs["start_new_session"])

    def test_restart_client_escalates_sigkill_for_stuck_backend_after_main_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            user = Path(tmp) / "user"
            user.mkdir()
            (user / "chatgpt.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=ChatGPT\nExec=chatgpt %U\n"
            )
            for pid, cmd, env in (
                (501, [b"/usr/lib/chatgpt/ChatGPT"], [b"DISPLAY=:0"]),
                (502, [b"/usr/lib/chatgpt/resources/codex", b"app-server"],
                 [b"CODEX_INTERNAL_ORIGINATOR_OVERRIDE=Codex Desktop"]),
            ):
                p = proc / str(pid)
                p.mkdir(parents=True)
                (p / "cmdline").write_bytes(b"\0".join(cmd) + b"\0")
                (p / "environ").write_bytes(b"\0".join(env) + b"\0")

            signals = []

            def fake_kill(pid, sig):
                signals.append((pid, sig))
                # Main exits on SIGTERM; backend ignores SIGTERM (e.g. stuck flushing telemetry) and exits on SIGKILL.
                if pid == 501 or sig == client.signal.SIGKILL:
                    target = proc / str(pid)
                    if target.exists():
                        for child in target.iterdir():
                            child.unlink()
                        target.rmdir()

            with patch.object(os, "kill", side_effect=fake_kill), patch.object(
                    client.subprocess, "Popen") as popen, patch.object(
                    system_proxy, "Desktop") as desktop, patch.object(
                    client.time, "sleep"):
                desktop.return_value.read.return_value = {"ignore-hosts": []}
                # Fast-forward monotonic clock so 2s grace finishes immediately in unit test.
                ticks = iter([0.0, 0.1, 0.2, 10.0, 10.1, 20.0, 20.1, 30.0])
                with patch.object(client.time, "monotonic", side_effect=lambda: next(ticks, 99.0)):
                    msg = client.restart_client(
                        "codex", expected_port=8899, proc_root=proc, wait_seconds=1.0,
                        user_dir=user, system_dirs=[],
                    )
                self.assertIn("127.0.0.1:8899", msg)
                self.assertIn((501, client.signal.SIGTERM), signals)
                self.assertIn((502, client.signal.SIGTERM), signals)
                self.assertIn((502, client.signal.SIGKILL), signals)
                popen.assert_called_once()

    def test_gsettings_single_thread_path_avoids_glib_settings_before_exec(self):
        saved = {"applied": {"mode": "manual", "http/port": 8899, "http/use-authentication": False}}
        values = {
            "mode": "manual",
            "http/port": 8899,
            "http/use-authentication": False,
            "ignore-hosts": [".local", "10.0.0.0/8"],
        }
        with patch.dict(os.environ, {}, clear=True), patch.object(
                system_proxy, "backup", return_value=saved), patch.object(
                subscription, "proxy_port", return_value=8899), patch.object(
                client.shutil, "which", return_value="/usr/bin/gsettings"), patch.object(
                client, "_gsettings_get", side_effect=lambda k: values.get(k)), patch.object(
                os, "execvp") as run:
            client.launch(["chatgpt"])
            run.assert_called_once_with("chatgpt", ["chatgpt"])
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:8899")
            self.assertIn(".local", os.environ["NO_PROXY"].split(","))
