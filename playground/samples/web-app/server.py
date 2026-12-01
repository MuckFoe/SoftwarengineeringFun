import base64
import hashlib
import itertools
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/about": ("about.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}
counter = itertools.count(1)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in FILES:
            name, kind = FILES[path]
            self.answer(200, kind, Path(name).read_bytes())
        elif path == "/api/count":
            body = json.dumps({"count": next(counter)}).encode()
            self.answer(200, "application/json", body)
        elif path == "/echo" and "Sec-WebSocket-Key" in self.headers:
            self.echo()
        else:
            self.answer(404, "text/plain", b"Not found\n")

    def answer(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def echo(self):
        """A WebSocket (RFC 6455) that sends every frame back."""
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()  # noqa: S324
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        while len(head := self.rfile.read(2)) == 2:
            kind, size = head[0] & 0x0F, head[1] & 0x7F
            if size >= 126:
                size = int.from_bytes(self.rfile.read(2 if size == 126 else 8))
            mask = self.rfile.read(4)
            data = self.rfile.read(size)
            data = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
            if kind == 9:  # a ping is answered with a pong
                self.frame(head[0] + 1, data)
            elif kind != 10:
                self.frame(head[0], data)
            if kind == 8:  # close
                break

    def frame(self, first, data):
        size = len(data)
        if size < 126:
            length = bytes([size])
        elif size < 65536:
            length = bytes([126]) + size.to_bytes(2)
        else:
            length = bytes([127]) + size.to_bytes(8)
        self.wfile.write(bytes([first]) + length + data)


try:
    print("Serving on port 8000")
    ThreadingHTTPServer(("", 8000), Handler).serve_forever()
except KeyboardInterrupt:
    print("Stopped")
