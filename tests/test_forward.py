from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from routelens.policy import read_policy
from routelens.scheduler import Scheduler, Request, Refused
from routelens.forward import Gateway, Target, UpstreamError

CONFIG = Path(__file__).resolve().parents[1] / "policies" / "routing.example.json"
MESSAGES = [{"role": "user", "content": "text"}]
REQ = Request("workspace", "op", "code", 64, 128)
BODY = {"choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 30, "completion_tokens": 55}}
STREAM = (b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
          b'data: {"choices":[{"finish_reason":"stop"}]}\n\n'
          b'data: {"choices":[],"usage":{"prompt_tokens":30,"completion_tokens":55}}\n\n'
          b'data: [DONE]\n\n')


class Connection:
    def __init__(self, code, body=b""):
        self.status = code
        self.buffer = BytesIO(body)
        self.closed = False

    def request(self, method, path, body, headers):
        self.payload = json.loads(body)
        self.urlpath = path

    def getresponse(self):
        return self

    def getheader(self, name, default):
        return "text/event-stream" if name == "Content-Type" else default

    def read(self, limit):
        return self.buffer.read(limit)

    def readline(self, limit):
        return self.buffer.readline(limit)

    def close(self):
        self.closed = True


class Forwarding(TestCase):
    def setUp(self):
        self.cfg = read_policy(CONFIG)
        self.e = Scheduler(self.cfg, ":memory:")
        self.addCleanup(self.e.close)
        self.targets = {
            key: Target("http://127.0.0.1:3000", "fixture", {m: key+"-"+m for m in value["offers"]},
                        unbilled_rejections=True, local_only=value["local"])
            for key, value in self.cfg["channels"].items()
        }

    def test_confirmed_unbilled_429_changes_channel_only(self):
        first, second = Connection(429), Connection(200, json.dumps(BODY).encode())
        with patch.object(Target, "connect", side_effect=[first, second]):
            receipt = Gateway(self.e, self.targets).send(REQ, MESSAGES)
        self.assertTrue(first.closed and second.closed)
        self.assertEqual(receipt.decision.attempt, 2)
        self.assertEqual(receipt.decision.channel, "primary-b")
        self.assertEqual(second.payload["model"], "primary-b-code-pro")
        self.assertEqual(receipt.body, BODY)
        self.assertEqual(self.e.usage("workspace")["held_nano_cny"], 0)

    def test_stream_cut_after_content_holds_funds_and_never_retries(self):
        frames = []
        with patch.object(Target, "connect", return_value=Connection(200, STREAM.split(b"data: [DONE]")[0])) as connect:
            with self.assertRaisesRegex(UpstreamError, "interrupted"):
                Gateway(self.e, self.targets).send(REQ, MESSAGES, emit=frames.append)
        self.assertEqual(connect.call_count, 1)
        self.assertTrue(frames)
        self.assertGreater(self.e.usage("workspace")["held_nano_cny"], 0)

    def test_successful_stream_passthrough_and_replay_protection(self):
        frames = []
        with patch.object(Target, "connect", return_value=Connection(200, STREAM)) as connect:
            gateway = Gateway(self.e, self.targets)
            receipt = gateway.send(REQ, MESSAGES, emit=frames.append)
            self.assertEqual(receipt.state, "success")
            self.assertEqual(b"".join(frames), STREAM)
            with self.assertRaisesRegex(Refused, "duplicate_request"):
                gateway.send(REQ, MESSAGES)
            self.assertEqual(connect.call_count, 1)

    def test_uncertain_status_is_not_automatically_replayed(self):
        bindings = {k: replace(v, unbilled_rejections=False) for k, v in self.targets.items()}
        with patch.object(Target, "connect", return_value=Connection(503)) as connect:
            with self.assertRaisesRegex(UpstreamError, "unknown"):
                Gateway(self.e, bindings).send(REQ, MESSAGES)
        self.assertEqual(connect.call_count, 1)
        self.assertGreater(self.e.usage("workspace")["held_nano_cny"], 0)

    def test_missing_usage_is_pending_not_free(self):
        data = json.dumps({"choices": BODY["choices"]}).encode()
        with patch.object(Target, "connect", return_value=Connection(200, data)):
            receipt = Gateway(self.e, self.targets).send(REQ, MESSAGES)
        self.assertEqual(receipt.state, "unmetered")
        self.assertTrue(self.e.resolve(receipt.decision.ticket, "0.001"))
        self.assertEqual(self.e.usage("workspace")["spent_nano_cny"], 1_000_000)

    def test_local_binding_cannot_be_replaced_by_remote_url(self):
        with self.assertRaises(ValueError):
            replace(self.targets["on-prem"], origin="https://other.example.org")
        with self.assertRaises(ValueError):
            Gateway(self.e, {k: v for k, v in self.targets.items() if k != "standby"})
