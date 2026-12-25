import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/ferry"))
import connection_history as h


class ConnectionHistoryTest(unittest.TestCase):
    def test_unique_relay_matches_and_ambiguous_counts(self):
        def line(local, peer, process, pid, tx, rx):
            return (f'0 0 127.0.0.1:{local} 127.0.0.1:{peer} users:(("{process}",pid={pid},fd=8)) '
                    f'bytes_sent:{tx} bytes_received:{rx}')
        def paths(pid):
            return {"42": "/usr/lib/systemd/systemd-socket-proxyd", "84": "/opt/Antigravity/bin/language_server",
                    "90": "/opt/google/chrome/chrome"}.get(pid, "")
        lines = [line(54000, 8899, "chrome", 90, 444, 777),
                 line(54001, 8899, "systemd-socket-", 42, 400, 800),
                 line(7890, 54321, "systemd-socket-", 42, 800, 400),
                 line(54321, 7890, "language_server", 84, 400, 800)]
        apps = h.socket_apps(lines, 8899, paths)
        self.assertEqual(apps[("127.0.0.1", 54000)], ("Chrome", "process"))
        self.assertEqual(apps[("127.0.0.1", 54001)], ("Antigravity", "inferred"))
        for duplicate in (line(7890, 54322, "systemd-socket-", 42, 800, 400),
                          line(54002, 8899, "systemd-socket-", 42, 400, 800)):
            self.assertEqual(h.socket_apps(lines + [duplicate], 8899, paths)[("127.0.0.1", 54001)], h.RELAY)
        self.assertEqual(h.socket_apps(lines[:-1], 8899, paths)[("127.0.0.1", 54001)], h.RELAY)

    def test_saved_route_remains_with_connection_and_reuse_is_separate(self):
        catalog = h.Catalog()
        catalog.names = {"Japan", "Singapore"}
        history = h.History({})
        conn = dict(id="a", start="2026-12-05T09:00:00.001234567Z",
                    metadata=dict(network="tcp", sourcePort="51234", sourceIP="127.0.0.1",
                                  host="example.com"), chains=["Japan", "AI-ROUTE-GPT"], download=7)
        now = h.started_at(conn["start"], 2000000000)
        row, = history.sample([conn], {("127.0.0.1", 51234): ("Codex", "inferred")}, catalog, now)
        self.assertEqual((row["route"], row["group"]), ("Japan", "GPT/Codex"))
        conn["chains"] = ["Singapore", "AI-ROUTE"]
        conn["download"] += 5
        row, = history.sample([conn], {}, catalog, now + 3)
        self.assertEqual((row["last"], row["basis"]), (now + 3, "inferred"))
        self.assertEqual((row["route"], row["group"]), ("Japan", "GPT/Codex"))
        reopened = h.History({"rows": [row]})
        other = dict(conn, start="2026-12-05T09:00:06Z", chains=["AI-ROUTE", "Singapore"])
        new, old = reopened.sample([other], {}, catalog, now + 10)
        self.assertTrue(new["active"])
        self.assertEqual((new["route"], new["app"]), ("Singapore", "未识别"))
        self.assertEqual((old["route"], old["app"], old["active"]), ("Japan", "Codex", False))
        self.assertEqual(reopened.sample([], {}, catalog, now + h.MAX_AGE + 20), [])

    def test_host_privacy_fallback_and_group_without_leaf(self):
        self.assertEqual(h.destination({"host": "https://example.com/a?token=x", "destinationIP": "::1"}), "::1")
        self.assertEqual(h.destination({"host": "joe:secret@example.com"}), "未知目标")
        self.assertEqual(h.attribution({"network": "udp", "sourceIP": "127.0.0.1", "sourcePort": 1},
                                       {("127.0.0.1", 1): ("Other app", "process")}), h.UNKNOWN)
        self.assertEqual(h.Catalog().describe(["AI-ROUTE-GPT"]), ("GPT/Codex", "线路未确认"))
        rows = [dict(id=str(i), started=i, last=i) for i in range(550)]
        self.assertEqual([r["last"] for r in h.recent(rows, 550)], list(range(549, 49, -1)))

    def test_app_name_strips_linux_deleted_suffix(self):
        self.assertEqual(h.app_name("/usr/bin/agy (deleted)"), "Antigravity")
        self.assertEqual(h.app_name("/usr/share/code/code (deleted)"), "code")
        self.assertEqual(h.app_name("/opt/Antigravity-2.42/antigravity-app (deleted)"), "Antigravity")
        self.assertEqual(h.app_name("", "agy (deleted)"), "Antigravity")
