import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"outputs/gemini-route"))
from pool_faults import FaultListener, failed_service


class DialSignalTests(unittest.TestCase):
    def test_attribution_uses_matching_selector_rule_and_destination(self):
        for key, group, host in (("openai","AI-ROUTE-GPT","api.openai.com"),
                                 ("claude","AI-ROUTE-CLAUDE","api.anthropic.com"),
                                 ("gemini","AI-ROUTE","gemini.google.com")):
            suffix = host.removeprefix("api.")
            message = f"[TCP] dial {group} (match DomainSuffix/{suffix}) 127.0.0.1:9000 --> {host}:443 error: timeout"
            event = dict(type="warning",payload=message)
            self.assertEqual(failed_service(event), key)
            for line in (message.replace(group, "other"),message.replace("DomainSuffix", "Match"),
                         message.replace(f"--> {host}",f"--> {host}.example"),message.replace(":443 error:",":22 error:")):
                self.assertIsNone(failed_service(dict(event,payload=line)))
            self.assertIsNone(failed_service(dict(event,type="info")))

    def test_duplicate_warnings_collapse_and_unrelated_text_is_discarded(self):
        listener=FaultListener()
        event=dict(type="warning",payload="[TCP] dial AI-ROUTE-GPT (match DomainSuffix/openai.com) local --> api.openai.com:443 error: sample")
        with patch("pool_faults.time.monotonic",side_effect=[1, 2]):
            listener.record(event)
            listener.record(event)
            listener.record({"payload":"anything unrelated"})
        self.assertEqual(listener.pending,{"openai":2})
