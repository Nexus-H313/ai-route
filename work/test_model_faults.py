import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "outputs/ferry"))
import model_faults as model


def runner(reason, stamp="1204 02:30:00.000000"):
    return (f"ERROR: logging before google.Init: I{stamp} 4321 run.go:308] "
            f"Run: attempt 1 failed ({reason}), retrying in 4s\n")


MODEL = 'request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": '
OAUTH = ('E1204 02:29:00.000000 12 server.go:1670] Failed to get OAuth token: failed to compute token: '
         'Post "https://oauth2.googleapis.com/token": ')


class ClassifyTest(unittest.TestCase):
    def test_model_failures(self):
        self.assertEqual(model.classify(runner(MODEL + "net/http: TLS handshake timeout")), "tls-timeout")
        self.assertEqual(model.classify(runner(MODEL + 'read tcp <local>-><peer>: read: connection reset by peer')), "tcp-reset")
        self.assertEqual(model.classify(runner("stream reading error: unexpected EOF")), "eof")

    def test_tcp_read_timeout(self):
        line = runner(MODEL + "read tcp <local>-><peer>: read: connection timed out")
        self.assertEqual(model.classify(line), "io-timeout")

    def test_oauth(self):
        self.assertEqual(model.classify(OAUTH + "net/http: TLS handshake timeout"), "oauth-tls-timeout")
        self.assertEqual(model.classify(OAUTH + "EOF"), "oauth-eof")
        for suffix in ("invalid_grant", "context canceled", "oauth2: cannot fetch token: 400 Bad Request: EOF"):
            self.assertIsNone(model.classify(OAUTH + suffix))
        self.assertIsNone(model.classify(OAUTH.replace("server.go", "remote_control.go") + "EOF"))
        self.assertIsNone(model.classify(OAUTH.replace("oauth2.googleapis.com", "other.test") + "EOF"))

    def test_ignore_unrelated_and_canceled(self):
        for line in (runner(MODEL + "RESOURCE_EXHAUSTED"), runner(MODEL + "context canceled: EOF"),
                     runner(MODEL + "context deadline exceeded"), runner("working"),
                     runner(MODEL + "EOF").replace("run.go", "remote_control_v2.go"),
                     runner(MODEL + "EOF").replace("daily-cloudcode-pa", "jetski-webchannel"),
                     runner("stream reading error: server returned status 403")):
            self.assertIsNone(model.classify(line))


class FollowerTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / "server.log"
        self.now = datetime(2026, 12, 4, 2, 30).timestamp()
        timer = patch.object(model.time, "time", return_value=self.now)
        self.clock = timer.start()
        self.addCleanup(timer.stop)

    def append(self, text):
        with self.path.open("a") as f:
            f.write(text)

    def test_from_end_and_partial(self):
        self.append(runner(MODEL + "EOF"))
        t = model.ModelFaultTail(self.path)
        self.assertEqual(t.poll(), [])
        msg = runner(MODEL + "net/http: TLS handshake timeout")
        self.append(msg[:-4])
        self.assertEqual(t.poll(), [])
        self.append(msg[-4:])
        self.assertEqual(t.poll(), ["tls-timeout"])
        self.assertEqual(t.poll(), [])

    def test_missing_rotated_copied_and_truncated(self):
        t = model.ModelFaultTail(self.path)
        self.assertEqual(t.poll(), [])
        first = runner(MODEL + "EOF")
        later = runner("stream reading error: unexpected EOF", "1204 02:30:01.000000")
        self.clock.return_value += 2
        self.append(first)
        self.assertEqual(t.poll(), ["eof"])
        self.path.rename(self.path.with_suffix(".old"))
        self.path.write_text(first + later)
        self.assertEqual(t.poll(), ["eof"])
        self.path.write_text("unrelated\n")
        self.assertEqual(t.poll(), [])
        self.append(runner(MODEL + "broken pipe", "1204 02:30:02.000000"))
        self.assertEqual(t.poll(), ["broken-pipe"])

    def test_stale_content_and_backlog(self):
        t = model.ModelFaultTail(self.path)
        self.clock.return_value += 3600
        self.append(runner(MODEL + "EOF"))
        self.assertEqual(t.poll(), [])
        self.append("a" * (model.MAX_READ + 3))
        self.assertEqual(t.poll(), [])
        self.append("\n" + runner(MODEL + "EOF", "1204 03:30:00.000000"))
        self.assertEqual(t.poll(), ["eof"])

    def test_existing_partial_at_start(self):
        msg = runner(MODEL + "EOF")
        self.append(msg[:48])
        t = model.ModelFaultTail(self.path)
        self.append(msg[48:])
        self.assertEqual(t.poll(), [])
        self.append(msg)
        self.assertEqual(t.poll(), ["eof"])

    def test_cli_log_dir_tails_existing_and_newly_created_cli_logs(self):
        cli_dir = self.path.parent / "cli-logs"
        cli_dir.mkdir()
        existing = cli_dir / "cli-20261204_020000.log"
        region_line = (
            "E1204 02:30:01.000000 51141 errorreport.go:282] agent executor error: "
            "generating and executing: transport error (InvalidArgument, HTTP 400): "
            "User location is not supported for the API use.\n"
        )
        existing.write_text(region_line, encoding="utf-8")
        t = model.ModelFaultTail(self.path, extra_log_dirs=(cli_dir,))
        # Pre-existing lines in existing cli log must not replay.
        self.assertEqual(t.poll(), [])
        # Appending a new region-block line to existing cli log is caught.
        self.clock.return_value += 2
        with existing.open("a", encoding="utf-8") as f:
            f.write(region_line.replace("02:30:01", "02:30:02"))
        self.assertEqual(t.poll(), ["region-block"])
        self.assertEqual(t.poll(), [])
        # A newly created cli-*.log after startup is read from offset 0 so early errors are caught.
        newer = cli_dir / "cli-20261204_023003.log"
        self.clock.return_value += 2
        newer.write_text(region_line.replace("02:30:01", "02:30:03").replace("51141", "51142"), encoding="utf-8")
        self.assertEqual(t.poll(), ["region-block"])
        self.assertEqual(t.poll(), [])


if __name__ == "__main__":
    unittest.main()
