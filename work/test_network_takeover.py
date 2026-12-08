import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/ferry/network"))
import handoff as h


class NetworkHandoffTests(unittest.TestCase):
    def test_targets_only_owner_and_recognized_processes(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t)
            def process(pid,exe,args=()):
                p=root/str(pid);p.mkdir()
                (p/"exe").symlink_to(exe)
                (p/"cmdline").write_bytes(b"\0".join(os.fsencode(a) for a in (exe,*args))+b"\0")
            process(12,"/opt/antigravity/resources/bin/language_server")
            process(13,"/opt/google/chrome/chrome",["--type=renderer"])
            process(14,"/opt/google/chrome/chrome",["--type=utility","--utility-sub-type=network.mojom.NetworkService"])
            process(15,"/usr/bin/node",["/tmp/node_modules/@google/gemini-cli/dist/index.js"])
            process(16,"/usr/lib/ferry/runtime/mihomo")
            process(17,"/usr/bin/curl",["gemini.google.com"])
            process(18,"/opt/chatgpt/resources/codex-code-mode-host")
            process(19,"/home/alice/.gemini/bin/agy",["--hub","--app_data_dir=antigravity"])
            self.assertEqual(h.clients(os.getuid(),root),{12:"ai",14:"browser",15:"ai",18:"ai",19:"ai"})
            self.assertEqual(h.covered_apps([12,14,15,18],root),["Antigravity"])
            self.assertEqual(h.covered_apps([14,15,18,19],root),["Antigravity"])
            self.assertEqual(h.covered_apps([14,15,18],root),[])
            self.assertEqual(h.clients(os.getuid()+1,root),{})

    def test_old_proxy_only_for_specified_local_proxy(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);(root/"12").mkdir()
            for value,want in (("http://127.0.0.1:7897",7897),("socks5h://localhost:9999",9999),
                               ("https://proxy.example:5555",0),("http://user@localhost:7897",0),
                               ("http://127.0.0.1:8899",0),("http://bad:x",0)):
                (root/"12/environ").write_bytes(("HTTPS_PROXY="+value+"\0").encode())
                self.assertEqual(h.old_port(12,8899,root),want)

    def test_browser_default_direct_and_ai_default_proxy(self):
        config=h.bridge_config(8899,(60101,60102,60103))
        self.assertEqual(config["rules"][-1],"MATCH,DIRECT")
        self.assertIn("IN-NAME,ai-4,FERRY",config["rules"])
        self.assertIn("DOMAIN-SUFFIX,chatgpt.com,FERRY",config["rules"])
        self.assertEqual({l["listen"] for l in config["listeners"]},{"::1","127.0.0.1"})
        self.assertTrue(all(l["type"]!="tun" for l in config["listeners"]))
        self.assertEqual(config["proxies"][0]["port"],8899)
        rules=h.nft_rules(1000,0x46e603e8,(60101,60102,60103),8899)
        self.assertNotIn("flush ruleset",rules)
        self.assertLess(rules.index("fib daddr type local return"),rules.index("redirect to :60101"))
        self.assertIn("meta skuid != 1000 return",rules)

    def test_load_libbpf_supports_so1_and_so0_fallback(self):
        sentinel = object()
        seen = []

        def fake_cdll(name, use_errno=False):
            seen.append(name)
            if name == "libbpf.so.0":
                return sentinel
            raise OSError("missing")

        with patch.object(h.C, "CDLL", side_effect=fake_cdll):
            self.assertIs(h._load_libbpf(), sentinel)
        self.assertEqual(seen, ["libbpf.so.1", "libbpf.so.0"])

        with patch.object(h.C, "CDLL", side_effect=OSError("missing")):
            with self.assertRaises(RuntimeError):
                h._load_libbpf()

    def test_ptr_failed_handles_libbpf1_without_get_error(self):
        marks = object.__new__(h.ProcessMarks)
        marks._get_error = None
        self.assertTrue(marks._ptr_failed(None))
        self.assertTrue(marks._ptr_failed(0))
        self.assertFalse(marks._ptr_failed(12345))

        marks._get_error = lambda ptr: -22 if ptr == 999 else 0
        self.assertTrue(marks._ptr_failed(999))
        self.assertFalse(marks._ptr_failed(12345))

    def test_chown_tree_recursively_restores_subdirs_and_files(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            sub = root / "nested"
            sub.mkdir()
            f = sub / "cache.db"
            f.write_bytes(b"ok")
            chowned = []
            with patch.object(os, "chown", side_effect=lambda p, u, g, **kw: chowned.append((str(p), u, g))):
                h._chown_tree(str(root), 0, 0)
            self.assertEqual(
                {p for p, u, g in chowned if (u, g) == (0, 0)},
                {str(root), str(sub), str(f)},
            )

    def test_trusted_core_exe_accepts_root_owned_deleted_binary_after_dpkg_upgrade(self):
        expected = "/usr/lib/ferry/runtime/mihomo"
        root_stat = os.stat_result((0o100755, 1, 1, 1, 0, 0, 100, 0, 0, 0))
        user_stat = os.stat_result((0o100755, 1, 1, 1, 1000, 1000, 100, 0, 0, 0))
        writable_stat = os.stat_result((0o100777, 1, 1, 1, 0, 0, 100, 0, 0, 0))
        with patch.object(os.path, "samefile", return_value=False), \
                patch.object(os, "readlink", return_value=f"{expected} (deleted)"), \
                patch.object(os, "stat", return_value=root_stat):
            self.assertTrue(h._trusted_core_exe(Path("/proc/1/exe"), expected))
        with patch.object(os.path, "samefile", return_value=False), \
                patch.object(os, "readlink", return_value=f"{expected} (deleted)"), \
                patch.object(os, "stat", return_value=user_stat):
            self.assertFalse(h._trusted_core_exe(Path("/proc/1/exe"), expected))
        with patch.object(os.path, "samefile", return_value=False), \
                patch.object(os, "readlink", return_value=f"{expected} (deleted)"), \
                patch.object(os, "stat", return_value=writable_stat):
            self.assertFalse(h._trusted_core_exe(Path("/proc/1/exe"), expected))
        with patch.object(os.path, "samefile", return_value=False), \
                patch.object(os, "readlink", return_value="/tmp/evil (deleted)"), \
                patch.object(os, "stat", return_value=root_stat):
            self.assertFalse(h._trusted_core_exe(Path("/proc/1/exe"), expected))

if __name__ == "__main__":
    unittest.main()
