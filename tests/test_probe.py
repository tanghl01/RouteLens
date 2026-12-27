"""Run a real loopback exchange against a synthetic HTTP server. No external requests."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
from threading import Thread
import unittest

from probe import inspect, inspect_stream


def event(data):
    return b"data: " + json.dumps(data).encode() + b"\r\n\r\n"


FIRST = event({"choices": [{"delta": {"content": "OK"}}]})
END = event({"choices": [{"delta": {}, "finish_reason": "stop"}]})
MARK = b"data: [DONE]\n\n"


@contextmanager
def endpoint(response):
    calls = []

    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "demo"}]}).encode())

        def do_POST(self):
            calls.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            self.wfile.write(response)

    with HTTPServer(("127.0.0.1", 0), Fake) as server:
        worker = Thread(target=server.serve_forever, args=(.01,))
        worker.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            worker.join()


class ProbeTests(unittest.TestCase):
    def test_model_listing_never_generates(self):
        with endpoint(b"") as (port, calls):
            self.assertEqual(inspect(port, "sample")["visible_models"], ["demo"])
            self.assertEqual(calls, ["/v1/models"])

    def test_unknown_model_not_forwarded(self):
        with endpoint(b"") as (port, calls):
            with self.assertRaises(ValueError):
                inspect(port, "sample", "other")
            self.assertEqual(calls, ["/v1/models"])

    def test_http_success_without_final_event(self):
        with endpoint(FIRST) as (port, calls):
            result = inspect(port, "sample", "demo")
            self.assertEqual(calls, ["/v1/models", "/v1/chat/completions"])
            self.assertEqual(result["http"], 200)
            self.assertFalse(result["complete"])

    def test_stream_complete(self):
        usage = event({"choices": [], "usage": {"total_tokens": 4}})
        with endpoint(b": keepalive\n\n" + FIRST + END + usage + MARK) as (port, _):
            result = inspect(port, "sample", "demo")
            self.assertTrue(result["complete"])
            self.assertEqual(result["reported_tokens"], {"total_tokens": 4})
            self.assertNotIn("OK", str(result))

    def test_marker_alone_or_abnormal_finish_is_not_success(self):
        length = event({"choices": [{"delta": {}, "finish_reason": "length"}]})
        for stream in [MARK, FIRST + MARK, FIRST + length + MARK, FIRST + END]:
            self.assertFalse(inspect_stream(BytesIO(stream))["complete"])

    def test_explicit_error_event(self):
        with self.assertRaises(ValueError):
            inspect_stream(BytesIO(FIRST + event({"error": "fixture"}) + MARK))
