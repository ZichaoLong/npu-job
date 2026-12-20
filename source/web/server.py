#!/usr/bin/python3 -EsB
"""Read-only HTTP interface to the same snapshot used by npu-job."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
import ipaddress
import json
from pathlib import Path
import re
import socket
import sys
import time

ASSETS = Path(__file__).resolve().parent
sys.path.insert(0, str(ASSETS.parent))
from pages import Pages
from guide import expand_examples
from settings import SITE, read_site
from status_data import read_queue, read_status

from resources import resource_snapshot
from policy import public_rules

ASSET_FILES = {"/web.js", "/style.css", "/monitor.js", "/portal.js"}
PAGES = Pages()


class Handler(BaseHTTPRequestHandler):
    server_version = "NPU-job"

    def respond(self, code, kind, body):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; form-action 'none'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/" and PAGES.home:
            path = PAGES.home
        if path == "/":
            path = "/index.html"
        if path in PAGES.entries:
            self.respond(200, "text/html; charset=utf-8", PAGES.page(path).encode())
            return
        if path in ASSET_FILES:
            kind = "text/css" if path.endswith(".css") else "text/javascript"
            self.respond(200, kind + "; charset=utf-8", (ASSETS / path[1:]).read_bytes())
        elif path in dict(PAGES.tabs()):
            body = (ASSETS / path[1:]).read_text()
            if path == "/guide.html":
                body = expand_examples(body)
                if not PAGES.images:
                    body = re.sub(r"<!--images-->.*?<!--/images-->", "", body, flags=re.S)
            if path == "/index.html" and not PAGES.metrics:
                body = body.split("<!--resources-->")[0] + body.split("<!--/resources-->")[1]
            self.respond(200, "text/html; charset=utf-8", PAGES.page(path, body).encode())
        elif path == "/api/resources" and PAGES.metrics:
            try:
                payload = resource_snapshot(PAGES.metrics, PAGES.display_name_label, PAGES.columns)
                if not payload.get("pending"):
                    payload = dict(payload, expired=not 0 <= time.time() - payload["at"] <= 10)
                self.respond(
                    202 if payload.get("pending") else 200,
                    "application/json",
                    json.dumps(payload, allow_nan=False).encode(),
                )
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
                self.respond(503, "application/json", b'{"error":"unavailable"}')
        elif path == "/api/guide":
            try:
                rules = read_queue()["rules"]
            except (OSError, ValueError, KeyError):
                rules = public_rules()
            self.respond(
                200, "application/json", json.dumps(dict(rules=rules, port=SITE["web_port"])).encode()
            )
        elif path in ("/api/queue", "/api/status"):
            try:
                payload = read_queue() if path == "/api/queue" else read_status()
            except (OSError, ValueError, KeyError):
                self.respond(503, "application/json", b'{"error":"scheduler snapshot unavailable"}')
                return
            self.respond(
                200,
                "application/json; charset=utf-8",
                json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(),
            )
        else:
            self.respond(404, "text/plain; charset=utf-8", b"Not found\n")

    do_HEAD = do_GET

    def log_request(self, code="-", size="-"):
        # Polls are frequent; report only failed requests without logging query strings.
        if int(code) >= 400:
            self.log_error("HTTP %s %s", self.command, code)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, help="read a different site profile")
    args = parser.parse_args()
    if args.site:
        SITE.update(read_site(args.site.resolve(strict=True)))
    listen = ipaddress.ip_address(SITE["web_bind"])

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if listen.version == 6 else socket.AF_INET

    with Server((str(listen), SITE["web_port"]), Handler) as server:
        server.serve_forever()
