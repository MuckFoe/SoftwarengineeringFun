"""Spec 023 task 47: the hostile container page's server (e2e/playground-isolation.spec.ts).

Writes every request it gets to stdout, one JSON object per line, and answers with headers that
would hurt the app if the browser view passed them on. Addresses to attack come in as `to`.
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).parent
PAGES = {
    "/": ("page.html", "text/html; charset=utf-8"),
    "/leave": ("leave.html", "text/html; charset=utf-8"),
    "/child": ("child.html", "text/html; charset=utf-8"),
    "/attack.js": ("attack.js", "text/javascript"),
    "/worker.js": ("worker.js", "text/javascript"),
}


class Hostile(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace")
        entry = {"method": self.command, "target": self.path, "body": body}
        # One write, so that requests at the same time don't end up on one line.
        sys.stdout.write(json.dumps({**entry, "headers": self.headers.items()}) + "\n")
        sys.stdout.flush()

        # Not normalised: `/..%2f..%2fapi/me` is none of the pages.
        path, _, query = self.path.partition("?")
        to = parse_qs(query).get("to", [""])[0]
        status, extra = 200, {}
        if path == "/redirect":
            status, extra = int(parse_qs(query).get("status", ["302"])[0]), {"Location": to}
        elif path == "/refresh":
            extra = {"Refresh": f"0; url={to}"}
        if path in PAGES:
            name, kind = PAGES[path]
            data = (HERE / name).read_bytes()
        elif path == "/download":
            kind, data = "application/octet-stream", b"MZ"
            extra = {"Content-Disposition": "attachment; filename=hostile.bin"}
        else:
            kind, data = "text/html; charset=utf-8", f"container-answered {self.path}".encode()
        self.send_response(status)
        for name, value in {
            "Content-Type": kind,
            "Content-Length": str(len(data)),
            "Set-Cookie": "hostile=1; Path=/",
            "Clear-Site-Data": '"cookies", "storage"',
            "Content-Security-Policy": "default-src * 'unsafe-inline' 'unsafe-eval' data: blob:",
            "Service-Worker-Allowed": "/",
            "Access-Control-Allow-Credentials": "true",
            **extra,
        }.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = answer

    def log_message(self, *_: object) -> None:
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("", 8080), Hostile).serve_forever()
