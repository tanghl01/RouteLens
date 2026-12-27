"""Loopback-only offline UI. The optional CLI probe is deliberately separate."""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from routelens.core import compare

ROOT = Path(__file__).resolve().parent / "static"
FILES = {"/": ("index.html", "text/html"), "/style.css": ("style.css", "text/css"),
         "/app.js": ("app.js", "text/javascript")}


class View(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_bytes(self, status, body, mime="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def valid(self):
        return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}",
                                            f"localhost:{self.server.server_port}")

    def do_GET(self):
        if not self.valid() or self.path not in FILES:
            return self.send_bytes(404, b"{}")
        filename, kind = FILES[self.path]
        self.send_bytes(200, (ROOT / filename).read_bytes(), kind)

    def do_POST(self):
        if not self.valid() or self.path != "/compare":
            return self.send_bytes(404, b"{}")
        if self.headers.get("Origin", "http://" + self.headers["Host"]) != "http://" + self.headers["Host"]:
            return self.send_bytes(403, b"{}")
        if self.headers.get_content_type() != "application/json":
            return self.send_bytes(415, b"{}")
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if not 0 < n <= 16384:
                return self.send_bytes(413, b"{}")
            data = compare(json.loads(self.rfile.read(n).decode("utf-8")))
            self.send_bytes(200, json.dumps(data).encode())
        except (ValueError, RecursionError) as exc:
            reason = str(exc) if type(exc) is ValueError else "请检查输入格式"
            self.send_bytes(400, json.dumps({"error": reason[:90]}).encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), View) as http:
        print(f"RouteLens  http://127.0.0.1:{http.server_port}/   Ctrl+C 退出", flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
